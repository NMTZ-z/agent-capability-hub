import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from ach.cli import main


VALID_FIXTURE_HTML = """<!doctype html>
<html lang="zh-CN"><head><title>Agent Capability Hub</title><style>body { color: #111; }</style></head>
<body><main><section id="hero">Agent Capability Hub 本地能力中枢，服务 Codex 与 Hermes。</section>
<section id="workflow"><h2>工作流程</h2><p>四步完成任务。</p></section>
<a href="#start">开始检索能力</a></main></body></html>
"""


class CliBehaviorTests(unittest.TestCase):
    def test_verify_runs_resolver_and_html_contract(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            expert = root / "library" / "experts" / "frontend"
            skill = root / "library" / "skills" / "landing-page-generator"
            expert.mkdir(parents=True)
            skill.mkdir(parents=True)
            (expert / "manifest.toml").write_text(
                'id = "frontend"\n'
                'type = "expert"\n'
                'name = "frontend"\n'
                'description = "responsive HTML landing page guidance"\n'
                'body = "PLAYBOOK.md"\n'
                'tags = ["frontend", "html", "landing-page"]\n'
                'trust_level = "reviewed"\n'
                '\n[compatibility]\n'
                'codex = true\n',
                encoding="utf-8",
            )
            (expert / "PLAYBOOK.md").write_text("# frontend\n", encoding="utf-8")
            (skill / "manifest.toml").write_text(
                'id = "landing-page-generator"\n'
                'type = "skill"\n'
                'name = "landing-page-generator"\n'
                'description = "single HTML landing page generator"\n'
                'body = "SKILL.md"\n'
                'tags = ["html", "landing-page"]\n'
                'trust_level = "reviewed"\n'
                '\n[compatibility]\n'
                'codex = true\n',
                encoding="utf-8",
            )
            (skill / "SKILL.md").write_text("# landing-page-generator\n", encoding="utf-8")
            output_path = root / "fixture.html"
            output_path.write_text(VALID_FIXTURE_HTML, encoding="utf-8")

            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(
                    main(["--root", str(root), "verify", "--output", str(output_path)]),
                    0,
                )

            report = json.loads(output.getvalue())
            self.assertTrue(report["ok"])
            self.assertEqual(report["selected"], ["frontend", "landing-page-generator"])
            self.assertTrue(report["html"]["checks"]["offline_resources"])

    def test_verify_forwards_target_agent(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            expert = root / "library" / "experts" / "frontend"
            skill = root / "library" / "skills" / "landing-page-generator"
            expert.mkdir(parents=True)
            skill.mkdir(parents=True)
            (expert / "manifest.toml").write_text(
                'id = "frontend"\n'
                'type = "expert"\n'
                'name = "frontend"\n'
                'description = "responsive HTML landing page guidance"\n'
                'body = "PLAYBOOK.md"\n'
                'tags = ["frontend", "html", "landing-page"]\n'
                'trust_level = "reviewed"\n'
                '\n[compatibility]\n'
                'hermes = true\n',
                encoding="utf-8",
            )
            (expert / "PLAYBOOK.md").write_text("# frontend\n", encoding="utf-8")
            (skill / "manifest.toml").write_text(
                'id = "landing-page-generator"\n'
                'type = "skill"\n'
                'name = "landing-page-generator"\n'
                'description = "single HTML landing page generator"\n'
                'body = "SKILL.md"\n'
                'tags = ["html", "landing-page"]\n'
                'trust_level = "reviewed"\n'
                '\n[compatibility]\n'
                'hermes = true\n',
                encoding="utf-8",
            )
            (skill / "SKILL.md").write_text("# landing-page-generator\n", encoding="utf-8")
            output_path = root / "fixture.html"
            output_path.write_text(VALID_FIXTURE_HTML, encoding="utf-8")

            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(
                    main(
                        [
                            "--root",
                            str(root),
                            "verify",
                            "--agent",
                            "hermes",
                            "--output",
                            str(output_path),
                        ]
                    ),
                    0,
                )

            report = json.loads(output.getvalue())
            self.assertTrue(report["ok"])
            self.assertEqual(report["agent"], "hermes")
            self.assertEqual(report["selected"], ["frontend", "landing-page-generator"])

    def test_index_then_search_is_available_from_cli(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            asset = root / "library" / "skills" / "pdf-analysis"
            asset.mkdir(parents=True)
            (asset / "manifest.toml").write_text(
                'id = "pdf-analysis"\ntype = "skill"\nname = "PDF analysis"\ndescription = "Extract tables"\nbody = "SKILL.md"\n',
                encoding="utf-8",
            )
            (asset / "SKILL.md").write_text("# PDF analysis\n", encoding="utf-8")

            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(main(["--root", str(root), "index"]), 0)
                self.assertEqual(main(["--root", str(root), "search", "PDF"]), 0)

            self.assertIn("pdf-analysis", output.getvalue())

    def test_index_explains_that_managed_entries_are_searched_live(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / '.review-choice-library' / 'entries').mkdir(parents=True)
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(main(['--root', str(root), 'index']), 0)
            result = json.loads(output.getvalue())
            self.assertEqual(result['indexed'], 0)
            self.assertIn('实时', result['managed_entries_note'])
            self.assertIn('MCP search_capabilities', result['managed_entries_note'])
            self.assertIn('CLI search', result['managed_entries_note'])

    def test_resolve_include_pilot_is_explicit_and_does_not_change_catalog(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            asset = root / "library" / "skills" / "pilot-skill"
            asset.mkdir(parents=True)
            (asset / "manifest.toml").write_text(
                'id = "pilot-skill"\n'
                'type = "skill"\n'
                'name = "pilot-skill"\n'
                'description = "Generate HTML landing pages."\n'
                'tags = ["html", "landing-page"]\n'
                'body = "BODY.md"\n'
                'trust_level = "reviewed"\n',
                encoding="utf-8",
            )
            (asset / "BODY.md").write_text("Generate HTML landing pages.\n", encoding="utf-8")
            catalog = root / "catalog"
            catalog.mkdir()
            annotations = catalog / "annotations.toml"
            annotations.write_text(
                '[assets."skill:pilot-skill"]\nstatus = "pilot"\n',
                encoding="utf-8",
            )

            def run_json(arguments: list[str]):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    self.assertEqual(main(arguments), 0)
                return json.loads(output.getvalue())

            default_plan = run_json(
                ["--root", str(root), "resolve", "生成 HTML landing page"]
            )
            pilot_plan = run_json(
                [
                    "--root",
                    str(root),
                    "resolve",
                    "生成 HTML landing page",
                    "--include-pilot",
                ]
            )

            self.assertFalse(default_plan["include_pilot"])
            self.assertEqual(default_plan["selected"], [])
            self.assertTrue(pilot_plan["include_pilot"])
            self.assertEqual([item["id"] for item in pilot_plan["selected"]], ["pilot-skill"])
            self.assertEqual(annotations.read_text(encoding="utf-8"), '[assets."skill:pilot-skill"]\nstatus = "pilot"\n')
            self.assertFalse((catalog / "promotion-log.jsonl").exists())

    def test_card_and_catalog_filters_are_available_from_cli(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            asset = root / "library" / "skills" / "catalog-skill"
            asset.mkdir(parents=True)
            (asset / "manifest.toml").write_text(
                'id = "catalog-skill"\n'
                'type = "skill"\n'
                'name = "Catalog skill"\n'
                'description = "Generate a web page"\n'
                'domains = ["web"]\n'
                'body = "SKILL.md"\n'
                'trust_level = "reviewed"\n',
                encoding="utf-8",
            )
            (asset / "SKILL.md").write_text("# Catalog skill\n", encoding="utf-8")

            def run_json(arguments: list[str]):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    self.assertEqual(main(arguments), 0)
                return json.loads(output.getvalue())

            index_payload = run_json(["--root", str(root), "index"])
            search_payload = run_json(
                ["--root", str(root), "search", "web", "--domain", "web", "--status", "enabled"]
            )
            card_payload = run_json(["--root", str(root), "card", "catalog-skill", "--type", "skill"])

            self.assertEqual(index_payload["catalog_statuses"], {"enabled": 1})
            self.assertEqual(search_payload[0]["id"], "catalog-skill")
            self.assertNotIn("body", card_payload)

    def test_report_usage_and_usage_metrics_are_available_from_cli(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            asset = root / "library" / "skills" / "catalog-skill"
            asset.mkdir(parents=True)
            (asset / "manifest.toml").write_text(
                'id = "catalog-skill"\n'
                'type = "skill"\n'
                'name = "Catalog skill"\n'
                'description = "Generate a web page"\n'
                'body = "SKILL.md"\n'
                'trust_level = "reviewed"\n'
                '\n[compatibility]\n'
                'codex = true\n',
                encoding="utf-8",
            )
            (asset / "SKILL.md").write_text("# Catalog skill\n", encoding="utf-8")

            def run_json(arguments: list[str]):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    self.assertEqual(main(arguments), 0)
                return json.loads(output.getvalue())

            run_json(["--root", str(root), "index"])
            report = run_json(
                [
                    "--root",
                    str(root),
                    "report-usage",
                    "catalog-skill",
                    "--type",
                    "skill",
                    "--agent",
                    "codex",
                    "--usage-mode",
                    "pilot",
                    "--outcome",
                    "success",
                    "--artifact-verification",
                    "yes",
                    "--evidence-ref",
                    ".scratch/result.html",
                    "--event-id",
                    "cli-event-1",
                ]
            )
            metrics = run_json(
                [
                    "--root",
                    str(root),
                    "usage-metrics",
                    "--capability-id",
                    "catalog-skill",
                    "--type",
                    "skill",
                ]
            )

            self.assertTrue(report["ok"])
            self.assertEqual(report["status"], "recorded")
            self.assertEqual(metrics["events"], 1)
            self.assertFalse(metrics["privacy"]["stored_raw_output"])

    def test_promote_requires_confirmation_and_records_audited_transition(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            asset = root / "library" / "skills" / "governed-skill"
            asset.mkdir(parents=True)
            (asset / "manifest.toml").write_text(
                'id = "governed-skill"\n'
                'type = "skill"\n'
                'name = "Governed skill"\n'
                'body = "SKILL.md"\n'
                'trust_level = "reviewed"\n',
                encoding="utf-8",
            )
            (asset / "SKILL.md").write_text("# Governed skill\n", encoding="utf-8")
            (root / "catalog").mkdir()
            (root / "catalog" / "annotations.toml").write_text(
                '[assets."skill:governed-skill"]\nstatus = "indexed"\n',
                encoding="utf-8",
            )

            def run_json(arguments: list[str], expected: int = 0):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    self.assertEqual(main(arguments), expected)
                return json.loads(output.getvalue())

            rejected = run_json(
                [
                    "--root",
                    str(root),
                    "promote",
                    "governed-skill",
                    "--type",
                    "skill",
                    "--to",
                    "candidate",
                    "--reason",
                    "静态审查完成",
                    "--evidence-ref",
                    ".scratch/review.md",
                ],
                expected=1,
            )
            self.assertEqual(rejected["status"], "confirmation_required")

            promoted = run_json(
                [
                    "--root",
                    str(root),
                    "promote",
                    "governed-skill",
                    "--type",
                    "skill",
                    "--to",
                    "candidate",
                    "--reason",
                    "静态审查完成",
                    "--evidence-ref",
                    ".scratch/review.md",
                    "--confirm",
                ]
            )
            self.assertEqual(promoted["capability"]["to_status"], "candidate")
            self.assertIn('status = "candidate"', (root / "catalog" / "annotations.toml").read_text(encoding="utf-8"))
            self.assertTrue((root / "catalog" / "promotion-log.jsonl").is_file())

    def test_withdraw_requires_confirmation_and_removes_default_eligibility(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            asset = root / "library" / "skills" / "withdrawn-skill"
            asset.mkdir(parents=True)
            (asset / "manifest.toml").write_text(
                'id = "withdrawn-skill"\n'
                'type = "skill"\n'
                'name = "withdrawn-skill"\n'
                'description = "Generate HTML landing pages."\n'
                'tags = ["html", "landing-page"]\n'
                'body = "BODY.md"\n'
                'trust_level = "reviewed"\n',
                encoding="utf-8",
            )
            (asset / "BODY.md").write_text("Generate HTML landing pages.\n", encoding="utf-8")
            catalog = root / "catalog"
            catalog.mkdir()
            annotations = catalog / "annotations.toml"
            annotations.write_text(
                '[assets."skill:withdrawn-skill"]\nstatus = "enabled"\n',
                encoding="utf-8",
            )

            def run_json(arguments: list[str], expected: int = 0):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    self.assertEqual(main(arguments), expected)
                return json.loads(output.getvalue())

            rejected = run_json(
                [
                    "--root",
                    str(root),
                    "withdraw",
                    "withdrawn-skill",
                    "--type",
                    "skill",
                    "--to",
                    "deprecated",
                    "--reason",
                    "能力已被替代",
                    "--evidence-ref",
                    ".scratch/review.md",
                ],
                expected=1,
            )
            self.assertEqual(rejected["status"], "confirmation_required")

            withdrawn = run_json(
                [
                    "--root",
                    str(root),
                    "withdraw",
                    "withdrawn-skill",
                    "--type",
                    "skill",
                    "--to",
                    "deprecated",
                    "--reason",
                    "能力已被替代",
                    "--evidence-ref",
                    ".scratch/review.md",
                    "--confirm",
                ]
            )
            self.assertTrue(withdrawn["ok"])
            self.assertEqual(withdrawn["status"], "withdrawn")
            self.assertEqual(withdrawn["decision"]["action"], "withdrawal")
            self.assertIn('status = "deprecated"', annotations.read_text(encoding="utf-8"))
            self.assertTrue((catalog / "promotion-log.jsonl").is_file())

            resolved = run_json(
                ["--root", str(root), "resolve", "生成 HTML landing page"]
            )
            self.assertEqual(resolved["selected"], [])

    def test_approve_moves_staged_asset_into_formal_library(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            staged = root / "staging" / "skills" / "safe-skill"
            staged.mkdir(parents=True)
            (staged / "manifest.toml").write_text(
                'id = "safe-skill"\ntype = "skill"\nname = "Safe skill"\nbody = "SKILL.md"\ntrust_level = "unreviewed"\n',
                encoding="utf-8",
            )
            (staged / "SKILL.md").write_text("# Safe skill\n", encoding="utf-8")

            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(
                    main(["--root", str(root), "approve", "safe-skill", "--type", "skill", "--trust", "reviewed"]),
                    0,
                )

            self.assertTrue((root / "library" / "skills" / "safe-skill" / "SKILL.md").exists())
            self.assertFalse(staged.exists())
            self.assertIn('"trust_level": "reviewed"', output.getvalue())

    def test_install_and_uninstall_skill_from_cli(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            asset = root / "library" / "skills" / "safe-skill"
            asset.mkdir(parents=True)
            (asset / "manifest.toml").write_text(
                'id = "safe-skill"\n'
                'type = "skill"\n'
                'name = "Safe skill"\n'
                'body = "SKILL.md"\n'
                'trust_level = "reviewed"\n\n'
                '[compatibility]\n'
                'codex = true\n',
                encoding="utf-8",
            )
            (asset / "SKILL.md").write_text("# Safe skill\n", encoding="utf-8")
            destination = root / "agent-skills"
            output = io.StringIO()

            with contextlib.redirect_stdout(output):
                self.assertEqual(
                    main(
                        [
                            "--root",
                            str(root),
                            "install",
                            "safe-skill",
                            "--agent",
                            "codex",
                            "--destination",
                            str(destination),
                        ]
                    ),
                    0,
                )
                self.assertEqual(
                    main(
                        [
                            "--root",
                            str(root),
                            "uninstall",
                            "safe-skill",
                            "--destination",
                            str(destination),
                        ]
                    ),
                    0,
                )

            self.assertFalse((destination / "safe-skill").exists())
            self.assertIn('"removed": true', output.getvalue())


if __name__ == "__main__":
    unittest.main()
