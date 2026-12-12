from __future__ import annotations

import io
import json
import sys
import tempfile
import types
import unittest
import sqlite3
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from ach.cli import main
from ach import __version__
from ach.server.mcp_server import create_server


def write_formal_asset(
    root: Path,
    plural: str,
    asset_id: str,
    tags: list[str],
    compatibility: str = "codex = true",
) -> None:
    asset = root / "library" / plural / asset_id
    asset.mkdir(parents=True)
    kind = plural[:-1]
    (asset / "manifest.toml").write_text(
        "\n".join(
            [
                f'id = "{asset_id}"',
                f'type = "{kind}"',
                f'name = "{asset_id}"',
                'description = "Generate HTML landing pages."',
                f'tags = {json.dumps(tags, ensure_ascii=False)}',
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


class FakeFastMCP:
    def __init__(self, name: str, *, json_response: bool, instructions: str = "") -> None:
        self.name = name
        self.json_response = json_response
        self._mcp_server = types.SimpleNamespace(version=None)
        self.tools: dict[str, object] = {}

    def tool(self, **kwargs: object):
        def register(function):
            self.tools[function.__name__] = getattr(function, "__wrapped__", function)
            return function

        return register


class FakeMCPServer:
    def __init__(self, name: str, **kwargs: object) -> None:
        self.name = name
        self.kwargs = kwargs
        self.tools: dict[str, object] = {}

    def tool(self, **kwargs: object):
        def register(function):
            self.tools[function.__name__] = getattr(function, "__wrapped__", function)
            return function

        return register


def fake_mcp_modules() -> tuple[types.ModuleType, types.ModuleType, types.ModuleType]:
    mcp_module = types.ModuleType("mcp")
    server_module = types.ModuleType("mcp.server")
    fastmcp_module = types.ModuleType("mcp.server.fastmcp")
    fastmcp_module.FastMCP = FakeFastMCP
    return mcp_module, server_module, fastmcp_module


class McpResolverBehaviorTests(unittest.TestCase):
    def test_mcp_exposes_versioned_capability_read_contract(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            modules = fake_mcp_modules()
            with patch.dict(
                sys.modules,
                dict(zip(("mcp", "mcp.server", "mcp.server.fastmcp"), modules)),
            ):
                server = create_server(root)

            contract = server.tools["get_capability_read_contract"]()

        self.assertEqual(contract["contract_id"], "ach.capability-read")
        self.assertEqual(contract["contract_version"], "2.0.0")
        self.assertEqual(contract["server_version"], __version__)
        self.assertIn("get_workflow", contract["read_tools"])
        self.assertIn("inspect_skill", contract["read_tools"])
        self.assertFalse(contract["identity"]["verified"])
        self.assertEqual(contract["authentication"]["http_server_authentication"], "not_provided")
        self.assertTrue(contract["recovery"]["client_owns_session"])
        self.assertIn("discard", contract["recovery"]["expired_http_session"])
        self.assertIn("404", contract["recovery"]["expired_http_session"])
        self.assertIn("report_usage", contract["errors"]["do_not_retry_automatically"])
        self.assertEqual(contract["recovery"]["resume_policy"], "exact_session_id_only_for_legacy_protocols")
        self.assertEqual(contract["recovery"]["modern_protocol"], "no_protocol_level_sessions")

    def test_read_contract_allowlist_matches_registered_read_tools(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            modules = fake_mcp_modules()
            with patch.dict(
                sys.modules,
                dict(zip(("mcp", "mcp.server", "mcp.server.fastmcp"), modules)),
            ):
                server = create_server(root)

            contract = server.tools["get_capability_read_contract"]()
            tool_groups = (
                {contract["contract_tool"]},
                set(contract["read_tools"]),
                set(contract["other_read_tools"]),
                set(contract["errors"]["do_not_retry_automatically"]),
            )
            self.assertEqual(set().union(*tool_groups), set(server.tools))
            self.assertEqual(sum(map(len, tool_groups)), len(set().union(*tool_groups)))
            self.assertFalse((root / "registry" / "usage.db").exists())
            self.assertFalse((root / "catalog" / "promotion-log.jsonl").exists())

    def test_unknown_capability_remains_a_tool_error_for_contract_consumer(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            modules = fake_mcp_modules()
            with patch.dict(
                sys.modules,
                dict(zip(("mcp", "mcp.server", "mcp.server.fastmcp"), modules)),
            ):
                server = create_server(root)

            with self.assertRaisesRegex(ValueError, "workflow not found: missing"):
                server.tools["get_workflow"]("missing")

    def test_read_contract_preserves_body_identity_and_explicit_feedback(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for plural in ("skills", "experts", "workflows"):
                write_formal_asset(root, plural, "html", ["html"], "read_only_mcp = true")
            modules = fake_mcp_modules()
            with patch.dict(sys.modules, dict(zip(
                    ("mcp", "mcp.server", "mcp.server.fastmcp"), modules))):
                server = create_server(root)
            for operation in (
                lambda: server.tools["search_capabilities"]("html"),
                lambda: server.tools["resolve_task"]("生成 HTML", agent="example-profile"),
                lambda: server.tools["inspect_skill"]("html"),
            ):
                operation()
                self.assertFalse((root / "registry" / "usage.db").exists())
            for agent, runtime in ((None, None), (" Hermes:Demo-Profile ", "hermes"),
                                   ("lingxi", "generic_mcp"), ("gugu", "generic_mcp"),
                                   ("测试助手", "generic_mcp")):
                for name in ("inspect_skill", "get_expert_playbook", "get_workflow", "get_capability_card"):
                    with self.subTest(agent=agent, tool=name):
                        args = ("html", "skill") if name == "get_capability_card" else ("html",)
                        if name == "get_capability_card":
                            brief = server.tools[name](*args, agent=agent)
                            self.assertNotIn("body", brief)
                            self.assertNotIn("usage_feedback", brief)
                            self.assertEqual(brief["next_call"]["arguments"].get("agent"), agent)
                            result = server.tools[name](*args, agent=agent, detail="full")
                        else:
                            result = server.tools[name](*args, agent=agent)
                        identity = agent.strip().lower() if agent else None
                        self.assertEqual(result["agent"],
                            {"identity": identity, "runtime": runtime} if agent else None)
                        feedback = result["usage_feedback"]
                        self.assertEqual(feedback["identity_source"], "caller_supplied" if agent else None)
                        self.assertIn("actual acting Agent", feedback["identity_guidance"])
                        self.assertTrue(feedback["reading_alone_is_not_usage"])
                        self.assertFalse(feedback["server_records_on_read"])
                        self.assertTrue(feedback["report_after_actual_use_before_final_response"])
                        self.assertEqual(feedback["capability_version"], result["version"])
                        self.assertEqual(feedback["report_arguments"]["agent"], identity)
                        self.assertEqual(feedback["tool"], "report_usage")
                        self.assertNotIn("usage_mode", feedback["report_arguments"])
                        if name != "get_capability_card":
                            self.assertEqual(result["body"], "Generate HTML landing pages.\n")
                        else:
                            self.assertNotIn("body", result)
            self.assertFalse((root / "registry" / "usage.db").exists())
            before = server.tools["get_capability_card"]("html", "skill")
            for index, agent in enumerate(("example-profile", "lingxi", "测试助手")):
                read = server.tools["inspect_skill"]("html", agent=agent)
                report_args = read["usage_feedback"]["report_arguments"]
                report = server.tools["report_usage"](**report_args, usage_mode="execution",
                    outcome="success", event_id=f"read-contract-{index}")
                self.assertTrue(report["changed"])
                self.assertFalse(server.tools["report_usage"](**report_args,
                    usage_mode="execution", outcome="success", event_id=f"read-contract-{index}")["changed"])
                metrics = server.tools["get_usage_metrics"](agent=agent)
                self.assertEqual(metrics["agents"], {agent: 1})
                self.assertEqual(metrics["usage_modes"]["execution"], 1)
            for operation in (lambda: server.tools["search_capabilities"]("html"),
                              lambda: server.tools["resolve_task"]("HTML"),
                              lambda: server.tools["inspect_skill"]("html")):
                operation()
                self.assertEqual(server.tools["get_usage_metrics"]()["events"], 3)
            self.assertEqual(before, server.tools["get_capability_card"]("html", "skill"))
            self.assertFalse((root / "catalog" / "promotion-log.jsonl").exists())
            with sqlite3.connect(root / "registry" / "usage.db") as db:
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertEqual(server._mcp_server.version, __version__)

    def test_mcp_inspect_agent_reports_codex_adapter_without_writing(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "repo"
            codex_home = Path(temp) / "codex-home"
            root.mkdir()
            codex_home.mkdir()
            mcp_module, server_module, fastmcp_module = fake_mcp_modules()
            with patch.dict(
                sys.modules,
                {
                    "mcp": mcp_module,
                    "mcp.server": server_module,
                    "mcp.server.fastmcp": fastmcp_module,
                },
            ):
                server = create_server(root, codex_home=codex_home)
                report = server.tools["inspect_agent"]("codex")

            self.assertTrue(report["supported"])
            self.assertEqual(report["adapter"], "codex")
            self.assertEqual(report["status"]["skills_root"], str(codex_home / ".codex" / "skills"))
            self.assertTrue(report["status"]["ready"])
            self.assertFalse((codex_home / ".codex").exists())

    def test_mcp_inspect_agent_reports_hermes_adapter_without_writing(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "repo"
            hermes_skills_root = Path(temp) / "hermes-skills"
            root.mkdir()
            mcp_module, server_module, fastmcp_module = fake_mcp_modules()
            with patch.dict(
                sys.modules,
                {
                    "mcp": mcp_module,
                    "mcp.server": server_module,
                    "mcp.server.fastmcp": fastmcp_module,
                },
            ):
                server = create_server(root, hermes_skills_root=hermes_skills_root)
                report = server.tools["inspect_agent"]("hermes")

            self.assertTrue(report["supported"])
            self.assertEqual(report["adapter"], "hermes")
            self.assertEqual(report["status"]["skills_root"], str(hermes_skills_root))
            self.assertTrue(report["status"]["ready"])
            self.assertFalse(hermes_skills_root.exists())

    def test_mcp_inspect_agent_reports_read_only_adapter_without_guessing(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mcp_module, server_module, fastmcp_module = fake_mcp_modules()
            with patch.dict(
                sys.modules,
                {
                    "mcp": mcp_module,
                    "mcp.server": server_module,
                    "mcp.server.fastmcp": fastmcp_module,
                },
            ):
                server = create_server(root)
                report = server.tools["inspect_agent"]("unknown-agent")
                assistant = server.tools["inspect_agent"]("测试助手")

            for item in (report, assistant):
                self.assertEqual(item["status"]["identity_source"], "caller_supplied")
                self.assertFalse(item["status"]["identity_verified"])
                self.assertFalse(item["status"]["profile_registration_checked"])
                self.assertFalse(item["status"]["host_runtime_checked"])
            self.assertEqual(assistant["status"]["profile"], "测试助手")
            self.assertFalse((root / "registry" / "usage.db").exists())

            self.assertTrue(report["supported"])
            self.assertEqual(report["adapter"], "generic_mcp")
            self.assertEqual(report["status"]["mode"], "read_only")
            self.assertFalse(report["status"]["writable"])
            self.assertIsNone(report["reason"])

    def test_mcp_install_for_unknown_agent_stays_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_formal_asset(root, "skills", "landing-page-generator", ["html", "landing-page"])
            mcp_module, server_module, fastmcp_module = fake_mcp_modules()
            with patch.dict(
                sys.modules,
                {
                    "mcp": mcp_module,
                    "mcp.server": server_module,
                    "mcp.server.fastmcp": fastmcp_module,
                },
            ):
                server = create_server(root)
                result = server.tools["install_skill"](
                    "landing-page-generator",
                    agent="lingxi",
                    confirm=True,
                )

            self.assertFalse(result["ok"])
            self.assertEqual(result["status"], "rejected")
            self.assertIn("read-only MCP", result["reason"])

    def test_mcp_install_skill_requires_confirmation_without_writing(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "repo"
            codex_home = Path(temp) / "codex-home"
            root.mkdir()
            codex_home.mkdir()
            write_formal_asset(root, "skills", "landing-page-generator", ["html", "landing-page"])
            mcp_module, server_module, fastmcp_module = fake_mcp_modules()
            with patch.dict(
                sys.modules,
                {
                    "mcp": mcp_module,
                    "mcp.server": server_module,
                    "mcp.server.fastmcp": fastmcp_module,
                },
            ):
                server = create_server(root, codex_home=codex_home)
                result = server.tools["install_skill"](
                    "landing-page-generator",
                    agent="codex",
                )

            self.assertFalse(result["ok"])
            self.assertEqual(result["status"], "confirmation_required")
            self.assertFalse(result["changed"])
            self.assertFalse((codex_home / ".codex").exists())

    def test_mcp_install_skill_with_confirmation_uses_codex_adapter(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "repo"
            codex_home = Path(temp) / "codex-home"
            root.mkdir()
            codex_home.mkdir()
            write_formal_asset(root, "skills", "landing-page-generator", ["html", "landing-page"])
            mcp_module, server_module, fastmcp_module = fake_mcp_modules()
            with patch.dict(
                sys.modules,
                {
                    "mcp": mcp_module,
                    "mcp.server": server_module,
                    "mcp.server.fastmcp": fastmcp_module,
                },
            ):
                server = create_server(root, codex_home=codex_home)
                result = server.tools["install_skill"](
                    "landing-page-generator",
                    agent="codex",
                    confirm=True,
                )

            target = codex_home / ".codex" / "skills" / "landing-page-generator"
            self.assertTrue(result["ok"])
            self.assertEqual(result["status"], "installed")
            self.assertTrue(result["changed"])
            self.assertEqual(result["result"]["agent"], "codex")
            self.assertTrue((target / ".ach-install.json").is_file())

    def test_mcp_install_skill_with_confirmation_uses_hermes_adapter(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "repo"
            hermes_skills_root = Path(temp) / "hermes-skills"
            root.mkdir()
            write_formal_asset(
                root,
                "skills",
                "landing-page-generator",
                ["html", "landing-page"],
                compatibility="hermes = true",
            )
            mcp_module, server_module, fastmcp_module = fake_mcp_modules()
            with patch.dict(
                sys.modules,
                {
                    "mcp": mcp_module,
                    "mcp.server": server_module,
                    "mcp.server.fastmcp": fastmcp_module,
                },
            ):
                server = create_server(root, hermes_skills_root=hermes_skills_root)
                result = server.tools["install_skill"](
                    "landing-page-generator",
                    agent="hermes",
                    confirm=True,
                )

            target = hermes_skills_root / "landing-page-generator"
            self.assertTrue(result["ok"])
            self.assertEqual(result["result"]["agent"], "hermes")
            self.assertTrue((target / ".ach-install.json").is_file())

    def test_mcp_resolve_task_reuses_cli_plan_contract(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_formal_asset(root, "experts", "frontend", ["frontend", "html", "页面"])
            write_formal_asset(root, "skills", "landing-page-generator", ["html", "landing-page", "介绍页"])

            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(
                    main(
                        [
                            "--root",
                            str(root),
                            "resolve",
                            "根据产品简介生成中文单文件 HTML 介绍页",
                            "--agent",
                            "codex",
                        ]
                    ),
                    0,
                )
            cli_plan = json.loads(output.getvalue())

            mcp_module, server_module, fastmcp_module = fake_mcp_modules()
            with patch.dict(
                sys.modules,
                {
                    "mcp": mcp_module,
                    "mcp.server": server_module,
                    "mcp.server.fastmcp": fastmcp_module,
                },
            ):
                server = create_server(root)
                self.assertIn("resolve_task", server.tools)
                self.assertIn("install_skill", server.tools)
                mcp_plan = server.tools["resolve_task"](
                    "根据产品简介生成中文单文件 HTML 介绍页", agent="codex"
                )

            self.assertEqual(mcp_plan, cli_plan)
            self.assertEqual(
                [item["id"] for item in mcp_plan["selected"]],
                ["frontend", "landing-page-generator"],
            )
            self.assertTrue(mcp_plan["agent_status"]["supported"])
            self.assertEqual(mcp_plan["agent_status"]["adapter"], "codex")
            self.assertEqual(mcp_plan["selected_skill_status"]["agent"], "codex")
            self.assertEqual(
                [item["id"] for item in mcp_plan["selected_skill_status"]["items"]],
                ["landing-page-generator"],
            )

    def test_mcp_resolve_task_accepts_agent_agnostic_call(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_formal_asset(root, "skills", "landing-page-generator", ["html", "landing-page"])
            mcp_module, server_module, fastmcp_module = fake_mcp_modules()
            with patch.dict(
                sys.modules,
                {
                    "mcp": mcp_module,
                    "mcp.server": server_module,
                    "mcp.server.fastmcp": fastmcp_module,
                },
            ):
                server = create_server(root)
                plan = server.tools["resolve_task"]("生成 HTML landing page")

            self.assertIsNone(plan["agent"])
            self.assertIsNone(plan["agent_status"])
            self.assertIsNone(plan["selected_skill_status"])
            self.assertEqual(plan["selected"][0]["compatibility"]["codex"], True)

    def test_mcp_resolve_task_requires_explicit_pilot_opt_in(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_formal_asset(root, "skills", "pilot-skill", ["html", "landing-page"])
            catalog = root / "catalog"
            catalog.mkdir()
            (catalog / "annotations.toml").write_text(
                '[assets."skill:pilot-skill"]\nstatus = "pilot"\n',
                encoding="utf-8",
            )
            mcp_module, server_module, fastmcp_module = fake_mcp_modules()
            with patch.dict(
                sys.modules,
                {
                    "mcp": mcp_module,
                    "mcp.server": server_module,
                    "mcp.server.fastmcp": fastmcp_module,
                },
            ):
                server = create_server(root)
                default_plan = server.tools["resolve_task"]("生成 HTML landing page")
                pilot_plan = server.tools["resolve_task"](
                    "生成 HTML landing page",
                    include_pilot=True,
                )

            self.assertFalse(default_plan["include_pilot"])
            self.assertEqual(default_plan["selected"], [])
            self.assertTrue(pilot_plan["include_pilot"])
            self.assertEqual([item["id"] for item in pilot_plan["selected"]], ["pilot-skill"])
            self.assertFalse((catalog / "promotion-log.jsonl").exists())

    def test_mcp_exposes_body_free_catalog_card_and_filters(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_formal_asset(root, "skills", "catalog-skill", ["web", "html"])
            asset = root / "library" / "skills" / "catalog-skill"
            manifest = (asset / "manifest.toml").read_text(encoding="utf-8")
            manifest = manifest.replace('\n\n[compatibility]', '\ndomains = ["web"]\n\n[compatibility]')
            (asset / "manifest.toml").write_text(manifest, encoding="utf-8")
            mcp_module, server_module, fastmcp_module = fake_mcp_modules()
            with patch.dict(
                sys.modules,
                {
                    "mcp": mcp_module,
                    "mcp.server": server_module,
                    "mcp.server.fastmcp": fastmcp_module,
                },
            ):
                server = create_server(root)
                card = server.tools["get_capability_card"]("catalog-skill", "skill")
                results = server.tools["search_capabilities"](
                    "HTML", domains=["web"], statuses=["enabled"]
                )

            self.assertEqual(card["id"], "catalog-skill")
            self.assertNotIn("body", card)
            self.assertEqual([item["id"] for item in results["items"]], ["catalog-skill"])

    def test_mcp_usage_feedback_is_append_only_and_metrics_are_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_formal_asset(root, "skills", "catalog-skill", ["web", "html"])
            mcp_module, server_module, fastmcp_module = fake_mcp_modules()
            with patch.dict(
                sys.modules,
                {
                    "mcp": mcp_module,
                    "mcp.server": server_module,
                    "mcp.server.fastmcp": fastmcp_module,
                },
            ):
                server = create_server(root)
                report = server.tools["report_usage"](
                    capability_id="catalog-skill",
                    capability_type="skill",
                    usage_mode="pilot",
                    outcome="success",
                    agent="codex",
                    artifact_verification="yes",
                    evidence_ref=".scratch/mcp-result.html",
                    event_id="mcp-event-1",
                )
                duplicate = server.tools["report_usage"](
                    capability_id="catalog-skill",
                    capability_type="skill",
                    usage_mode="pilot",
                    outcome="success",
                    agent="codex",
                    artifact_verification="yes",
                    evidence_ref=".scratch/mcp-result.html",
                    event_id="mcp-event-1",
                )
                metrics = server.tools["get_usage_metrics"](
                    capability_id="catalog-skill",
                    capability_type="skill",
                )

            self.assertTrue(report["ok"])
            self.assertEqual(report["status"], "recorded")
            self.assertEqual(duplicate["status"], "duplicate")
            self.assertEqual(metrics["events"], 1)
            self.assertFalse(metrics["privacy"]["stored_raw_task"])
            self.assertFalse(metrics["privacy"]["stored_raw_output"])

    def test_mcp_promotion_requires_confirmation_and_updates_catalog_only(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_formal_asset(root, "skills", "governed-skill", ["web"])
            (root / "catalog").mkdir()
            (root / "catalog" / "annotations.toml").write_text(
                '[assets."skill:governed-skill"]\nstatus = "indexed"\n',
                encoding="utf-8",
            )
            mcp_module, server_module, fastmcp_module = fake_mcp_modules()
            with patch.dict(
                sys.modules,
                {
                    "mcp": mcp_module,
                    "mcp.server": server_module,
                    "mcp.server.fastmcp": fastmcp_module,
                },
            ):
                server = create_server(root)
                rejected = server.tools["promote_capability"](
                    capability_id="governed-skill",
                    capability_type="skill",
                    target_status="candidate",
                    reason="静态审查完成",
                    evidence_refs=[".scratch/review.md"],
                )
                promoted = server.tools["promote_capability"](
                    capability_id="governed-skill",
                    capability_type="skill",
                    target_status="candidate",
                    reason="静态审查完成",
                    evidence_refs=[".scratch/review.md"],
                    confirm=True,
                )
                card = server.tools["get_capability_card"]("governed-skill", "skill")

            self.assertEqual(rejected["status"], "confirmation_required")
            self.assertFalse(rejected["changed"])
            self.assertTrue(promoted["ok"])
            self.assertEqual(card["catalog_status"], "candidate")
            self.assertEqual(promoted["capability"]["trust_level"], "reviewed")
            self.assertTrue((root / "library" / "skills" / "governed-skill" / "BODY.md").is_file())
            self.assertTrue((root / "catalog" / "promotion-log.jsonl").is_file())

    def test_mcp_prompt_only_cohort_promotes_multiple_members(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            ids = ["cohort-expert-a", "cohort-expert-b"]
            for capability_id in ids:
                asset = root / "library" / "experts" / capability_id
                asset.mkdir(parents=True)
                (asset / "manifest.toml").write_text(
                    f'id = "{capability_id}"\n'
                    'type = "expert"\n'
                    f'name = "{capability_id}"\n'
                    'description = "A focused prompt-only advisory expert."\n'
                    'body = "PLAYBOOK.md"\n'
                    'trust_level = "reviewed"\n'
                    '\n'
                    '[permissions]\n'
                    'filesystem_read = false\n'
                    'filesystem_write = false\n'
                    'network = false\n'
                    'shell = false\n'
                    'subprocess = false\n'
                    'credentials = false\n'
                    '\n'
                    '[compatibility]\n'
                    'codex = "unknown"\n'
                    'hermes = "unknown"\n'
                    'generic_mcp = false\n'
                    'read_only_mcp = true\n',
                    encoding="utf-8",
                )
                (asset / "PLAYBOOK.md").write_text(
                    "## ACH normalized boundary\n\nReturn advisory drafts from user-supplied facts.\n",
                    encoding="utf-8",
                )
            (root / "catalog").mkdir()
            (root / "catalog" / "annotations.toml").write_text(
                "".join(
                    f'[assets."expert:{capability_id}"]\nstatus = "candidate"\n'
                    for capability_id in ids
                ),
                encoding="utf-8",
            )
            mcp_module, server_module, fastmcp_module = fake_mcp_modules()
            with patch.dict(
                sys.modules,
                {
                    "mcp": mcp_module,
                    "mcp.server": server_module,
                    "mcp.server.fastmcp": fastmcp_module,
                },
            ):
                server = create_server(root)
                kwargs = {
                    "cohort_id": "prompt-only-001",
                    "members": [{"id": capability_id, "type": "expert"} for capability_id in ids],
                    "reason": "纯文字 prompt-only 批次静态审查完成",
                    "evidence_refs": [".scratch/reviews/prompt-only-cohort.md"],
                }
                rejected = server.tools["promote_prompt_only_cohort"](**kwargs)
                promoted = server.tools["promote_prompt_only_cohort"](**kwargs, confirm=True)
                cards = [server.tools["get_capability_card"](capability_id, "expert") for capability_id in ids]

            self.assertEqual(rejected["status"], "confirmation_required")
            self.assertFalse(rejected["changed"])
            self.assertTrue(promoted["ok"])
            self.assertEqual(promoted["count"], 2)
            self.assertEqual([card["catalog_status"] for card in cards], ["enabled", "enabled"])

    def test_mcp_withdrawal_requires_confirmation_and_updates_catalog_only(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_formal_asset(root, "skills", "withdrawn-skill", ["web"])
            (root / "catalog").mkdir()
            (root / "catalog" / "annotations.toml").write_text(
                '[assets."skill:withdrawn-skill"]\nstatus = "enabled"\n',
                encoding="utf-8",
            )
            mcp_module, server_module, fastmcp_module = fake_mcp_modules()
            with patch.dict(
                sys.modules,
                {
                    "mcp": mcp_module,
                    "mcp.server": server_module,
                    "mcp.server.fastmcp": fastmcp_module,
                },
            ):
                server = create_server(root)
                self.assertIn("withdraw_capability", server.tools)
                rejected = server.tools["withdraw_capability"](
                    capability_id="withdrawn-skill",
                    capability_type="skill",
                    target_status="suspended",
                    reason="需要重新审查",
                    evidence_refs=[".scratch/review.md"],
                )
                withdrawn = server.tools["withdraw_capability"](
                    capability_id="withdrawn-skill",
                    capability_type="skill",
                    target_status="suspended",
                    reason="需要重新审查",
                    evidence_refs=[".scratch/review.md"],
                    confirm=True,
                )
                card = server.tools["get_capability_card"]("withdrawn-skill", "skill")

            self.assertEqual(rejected["status"], "confirmation_required")
            self.assertFalse(rejected["changed"])
            self.assertTrue(withdrawn["ok"])
            self.assertEqual(withdrawn["status"], "withdrawn")
            self.assertEqual(card["catalog_status"], "suspended")
            self.assertNotIn("next_call", card)
            self.assertTrue((root / "catalog" / "promotion-log.jsonl").is_file())

    def test_mcp_v2_server_name_is_supported(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_formal_asset(root, "skills", "landing-page-generator", ["html", "landing-page"])
            mcp_module, server_module, _ = fake_mcp_modules()
            server_module.MCPServer = FakeMCPServer
            with patch.dict(
                sys.modules,
                {
                    "mcp": mcp_module,
                    "mcp.server": server_module,
                    "mcp.server.fastmcp": None,
                },
            ):
                server = create_server(root)

            self.assertEqual(server.name, "Agent Capability Hub")
            self.assertEqual(server.kwargs["version"], __version__)
            self.assertIn("resolve_task", server.tools)

    def test_optional_mcp_dependency_error_is_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            with patch.dict(sys.modules, {"mcp": None, "mcp.server": None, "mcp.server.fastmcp": None}):
                with self.assertRaisesRegex(RuntimeError, "MCP support is optional"):
                    create_server(Path(temp))


if __name__ == "__main__":
    unittest.main()
