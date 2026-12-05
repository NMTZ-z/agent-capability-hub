"""Usage reports at the public read/report boundary with original local packages."""
import asyncio
import contextlib
import io
import importlib.util
import json
import unittest

from ach.capability_resources import read_resource
from ach.cli import main
from tests import test_onboarding_mcp as onboarding
from ach.feedback import read_usage_metrics, record_usage_report
from tests import test_review_choice_library as fixtures


class ManagedFeedbackTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.ReviewChoiceLibraryTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.configured(ids=[self.fixture.ids[0]])
        value = self.fixture.service.read("fixture-0", "skill")
        self.binding = {k: value[k] for k in ("id", "type", "version", "manifest_digest")}

    def test_managed_read_supplies_version_bound_report_and_does_not_record_use(self):
        page = read_resource(self.fixture.root, "fixture-0", "skill", self.binding, agent="sample-agent-a")
        self.assertEqual(read_usage_metrics(self.fixture.root)["events"], 0)
        feedback = page["usage_feedback"]
        self.assertEqual(feedback["report_arguments"]["read_binding"], self.binding)
        result = record_usage_report(self.fixture.root, **feedback["report_arguments"],
            usage_mode="pilot", outcome="success", artifact_verification="yes",
            evidence_ref="output/brief.md", event_id="managed-1")
        self.assertTrue(result["changed"])
        self.assertEqual(result["capability"]["version"], self.binding["version"])
        self.assertEqual(result["capability"]["source_id"], self.binding["manifest_digest"])
        metrics = read_usage_metrics(self.fixture.root, agent="sample-agent-a")
        self.assertEqual(metrics["actual_use"]["verified_successes"], 1)

    @unittest.skipUnless(importlib.util.find_spec("mcp"), "optional MCP SDK not installed")
    def test_cli_and_mcp_report_the_same_read_binding_and_preserve_agent_counts(self):
        args = {"capability_id": "fixture-0", "capability_type": "skill", "read_binding": self.binding,
                "agent": "sample-agent-a", "usage_mode": "pilot", "outcome": "success", "event_id": "cli-1"}
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            status = main(["--root", str(self.fixture.root), "report-usage", "fixture-0", "--type", "skill",
                "--agent", "sample-agent-a", "--usage-mode", "pilot", "--outcome", "success", "--event-id", "cli-1",
                "--read-binding", json.dumps(self.binding)])
        self.assertEqual(status, 0)
        self.assertTrue(json.loads(output.getvalue())["changed"])
        async def journey():
            from mcp import ClientSession
            from mcp.client.stdio import stdio_client
            helper = onboarding.OnboardingMcpTests()
            async with stdio_client(helper.parameters(self.fixture.root)) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    duplicate = await helper.call(session, "report_usage", args)
                    self.assertEqual(duplicate["status"], "duplicate")
                    conflict = await helper.call(session, "report_usage", {**args, "agent": "sample-agent-b"})
                    self.assertEqual(conflict["status"], "rejected")
                    other = await helper.call(session, "report_usage", {**args, "agent": "sample-agent-b", "event_id": "mcp-2"})
                    self.assertTrue(other["changed"])
                    metrics = await helper.call(session, "get_usage_metrics")
                    self.assertEqual(metrics["agents"], {"sample-agent-a": 1, "sample-agent-b": 1})
                    self.assertEqual(metrics["actual_use"]["events"], 2)
        asyncio.run(journey())

    def test_incomplete_forged_and_withdrawn_bindings_cannot_record_use(self):
        first = dict(capability_id="fixture-0", capability_type="skill", agent="sample-agent-a",
                     usage_mode="pilot", outcome="success", read_binding=self.binding, event_id="old")
        record_usage_report(self.fixture.root, **first)
        for binding in (None, {**self.binding, "version": "2.0.0"},
                        {**self.binding, "manifest_digest": "0" * 64}):
            with self.subTest(binding=binding), self.assertRaisesRegex(ValueError, "binding"):
                record_usage_report(self.fixture.root, **{**first, "read_binding": binding, "event_id": "invalid"})
        self.fixture.service.withdraw(self.binding["manifest_digest"])
        with self.assertRaises((ValueError, OSError)):
            record_usage_report(self.fixture.root, **{**first, "event_id": "withdrawn"})
        self.assertEqual(read_usage_metrics(self.fixture.root)["events"], 1)

    def test_original_report_retry_survives_withdrawal_but_new_use_is_rejected(self):
        args = dict(capability_id="fixture-0", capability_type="skill", agent="sample-agent-a",
            usage_mode="pilot", outcome="success", read_binding=self.binding, event_id="committed")
        original = record_usage_report(self.fixture.root, **args)
        self.fixture.service.withdraw(self.binding["manifest_digest"])
        retry = record_usage_report(self.fixture.root, **args)
        self.assertEqual(retry["status"], "duplicate")
        self.assertEqual(retry["capability"], original["capability"])
        with self.assertRaises(ValueError):
            record_usage_report(self.fixture.root, **{**args, "outcome": "failure"})
        with self.assertRaises((ValueError, OSError)):
            record_usage_report(self.fixture.root, **{**args, "event_id": "new"})
        self.assertEqual(read_usage_metrics(self.fixture.root)["events"], 1)

    def test_complete_package_without_primary_guidance_can_report_acquisition(self):
        job = self.fixture.configured(ids=[self.fixture.ids[1]])
        binding = {"id": "fixture-1", "type": "expert", "version": self.fixture.manifest["source"]["commit"],
                   "manifest_digest": job}
        args = dict(capability_id="fixture-1", capability_type="expert", agent="sample-agent-a",
                    usage_mode="acquisition", outcome="success", read_binding=binding, event_id="acquired")
        self.assertTrue(record_usage_report(self.fixture.root, **args)["changed"])
        self.assertEqual(read_usage_metrics(self.fixture.root)["usage_modes"]["acquisition"], 1)
        self.assertEqual(read_usage_metrics(self.fixture.root)["actual_use"]["events"], 0)
        with self.assertRaises((ValueError, OSError)):
            record_usage_report(self.fixture.root, **{**args, "usage_mode": "execution", "event_id": "not-executed"})

    def test_changed_retained_bytes_cannot_supply_execution_evidence(self):
        retained = self.fixture.root / ".review-choice-library/entries/skills/fixture-0/complete/SKILL.md"
        retained.write_text("Changed bytes without a new review")
        with self.assertRaises((ValueError, OSError)):
            record_usage_report(self.fixture.root, capability_id="fixture-0", capability_type="skill",
                agent="sample-agent-a", usage_mode="execution", outcome="success", read_binding=self.binding,
                artifact_verification="yes", evidence_ref="output/result.md", event_id="tampered")
        self.assertEqual(read_usage_metrics(self.fixture.root)["events"], 0)
