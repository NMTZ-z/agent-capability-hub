from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from ach.feedback import UsageStore, build_usage_event, read_usage_metrics, record_usage_report
from ach.registry.indexer import index_library
from ach.registry.models import Capability
from ach.registry.store import CapabilityStore


def make_capability() -> Capability:
    return Capability(
        id="catalog-skill",
        type="skill",
        name="Catalog skill",
        description="Generate a web page.",
        body="# Catalog skill\n",
        body_path="SKILL.md",
        asset_path="library/skills/catalog-skill",
        tags=["web"],
        domains=["web"],
        functions=["generation"],
        source="test",
        source_id="test/catalog-skill",
        trust_level="reviewed",
        version="1.0.0",
        compatibility={"codex": True},
        catalog_status="enabled",
        readiness="ready",
        execution_mode="prompt_only",
    )


class UsageFeedbackTests(unittest.TestCase):
    def test_inspection_and_installation_cannot_supply_actual_use_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            with UsageStore(Path(temp) / "usage.db") as store:
                for mode in ("inspection", "recommendation", "installation"):
                    for index in range(3):
                        store.append(build_usage_event(
                            make_capability(), agent="sample-agent-b", usage_mode=mode,
                            outcome="success", artifact_verification="yes",
                            evidence_ref="evidence/checked.md", event_id=f"{mode}-{index}"))
                metrics = store.metrics()
                self.assertFalse(metrics["promotion_hint"]["candidate_for_manual_review"])
                self.assertEqual(metrics["actual_use"]["events"], 0)
                self.assertEqual(metrics["usage_modes"], {
                    "inspection": 3, "recommendation": 3, "installation": 3,
                    "pilot": 0, "execution": 0, "acquisition": 0})
                # Reading evidence cannot fill the artifact/reference gap for real use.
                for index in range(3):
                    store.append(build_usage_event(make_capability(), agent="sample-agent-b",
                        usage_mode="execution", outcome="success", event_id=f"use-{index}"))
                self.assertFalse(store.metrics()["promotion_hint"]["candidate_for_manual_review"])
                store.append(build_usage_event(make_capability(), agent="sample-agent-b",
                    usage_mode="pilot", outcome="success", artifact_verification="yes",
                    evidence_ref="evidence/result.md", event_id="verified"))
                metrics = store.metrics()
                self.assertTrue(metrics["promotion_hint"]["candidate_for_manual_review"])
                self.assertEqual(metrics["actual_use"]["successful_events"], 4)
                self.assertEqual(metrics["by_capability"]["skill:catalog-skill"]["usage_modes"]["execution"], 3)

    def test_promotion_evidence_does_not_pool_capabilities_or_versions(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            with UsageStore(Path(temp) / "usage.db") as store:
                for index, cap in enumerate((make_capability(),
                        replace(make_capability(), id="other"),
                        replace(make_capability(), version="2.0.0"))):
                    store.append(build_usage_event(cap, agent="lingxi", usage_mode="execution",
                        outcome="success", artifact_verification="yes",
                        evidence_ref="evidence/result.md", event_id=f"event-{index}"))
                self.assertFalse(store.metrics()["promotion_hint"]["candidate_for_manual_review"])

    def test_acquisition_event_does_not_claim_task_success(self) -> None:
        with tempfile.TemporaryDirectory() as temp, UsageStore(Path(temp) / "usage.db") as store:
            store.append(build_usage_event(make_capability(), agent="sample-agent-a", usage_mode="acquisition",
                                           outcome="success", event_id="downloaded"))
            self.assertEqual(store.metrics()["usage_modes"]["acquisition"], 1)
            self.assertEqual(store.metrics()["actual_use"]["successful_events"], 0)

    def test_raw_feedback_fields_are_not_accepted(self) -> None:
        for field in ("task_text", "raw_task", "output", "raw_output", "notes", "feedback"):
            with self.subTest(field=field), self.assertRaises(TypeError):
                build_usage_event(make_capability(), agent=None, usage_mode="inspection",
                                  outcome="success", **{field: "DO_NOT_STORE"})

    def test_identifier_and_evidence_fields_reject_prose_and_secret_urls(self) -> None:
        for field, value in (("agent", "Here is the raw user task"),
                             ("evidence_ref", "Here is the raw output"),
                             ("evidence_ref", "https://host/result?token=SECRET"),
                             ("evidence_ref", "evidence/result#SECRET")):
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                build_usage_event(make_capability(), usage_mode="inspection", outcome="success",
                                  **{"agent": None, field: value})

    def test_store_is_append_only_and_event_id_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "usage.db"
            event = build_usage_event(
                make_capability(),
                agent="codex",
                usage_mode="pilot",
                outcome="success",
                assessment="useful",
                artifact_verification="yes",
                evidence_ref=".scratch/verification/result.html",
                event_id="event-1",
            )

            with UsageStore(path) as store:
                self.assertTrue(store.append(event))
                self.assertFalse(store.append(event))
                with self.assertRaises(sqlite3.IntegrityError):
                    store.connection.execute(
                        "UPDATE usage_events SET outcome = 'failure' WHERE event_id = 'event-1'"
                    )
                with self.assertRaises(sqlite3.IntegrityError):
                    store.connection.execute("DELETE FROM usage_events WHERE event_id = 'event-1'")

    def test_event_id_retry_rejects_changed_payload_and_ignores_new_timestamp(self) -> None:
        with tempfile.TemporaryDirectory() as temp, UsageStore(Path(temp) / "usage.db") as store:
            event = build_usage_event(make_capability(), agent="sample-agent-a", usage_mode="pilot",
                                      outcome="success", event_id="stable")
            store.append(event)
            self.assertFalse(store.append(replace(event, reported_at="2099-01-01T00:00:00Z")))
            for change in ({"outcome": "failure"}, {"agent": "sample-agent-b"},
                           {"source_id": "other-source"}, {"capability_version": "2.0"}):
                with self.subTest(change=change), self.assertRaisesRegex(ValueError, "event_id"):
                    store.append(replace(event, **change))
            self.assertEqual(store.metrics()["events"], 1)

    def test_same_declared_version_from_different_sources_cannot_pool_review_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as temp, UsageStore(Path(temp) / "usage.db") as store:
            for n, source in enumerate(("source-a", "source-a", "source-b")):
                store.append(build_usage_event(replace(make_capability(), source_id=source),
                    agent="sample-agent-a", usage_mode="pilot", outcome="success", artifact_verification="yes",
                    evidence_ref="output/result.md", event_id=f"source-{n}"))
            metrics = store.metrics()
            self.assertFalse(metrics["promotion_hint"]["candidate_for_manual_review"])
            groups = metrics["promotion_hint"]["by_capability_version"]
            self.assertEqual({g["source_id"]: g["actual_use"]["events"] for g in groups},
                             {"source-a": 2, "source-b": 1})

    def test_verified_actual_use_requires_an_artifact_reference(self) -> None:
        with self.assertRaisesRegex(ValueError, "evidence_ref"):
            build_usage_event(make_capability(), agent="sample-agent-a", usage_mode="execution",
                              outcome="success", artifact_verification="yes")

    def test_metrics_are_advisory_and_do_not_include_raw_content(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "usage.db"
            capability = make_capability()
            events = [
                build_usage_event(
                    capability,
                    agent="codex",
                    usage_mode="pilot",
                    outcome="success",
                    assessment="useful",
                    artifact_verification="yes",
                    evidence_ref=".scratch/verification/one.html",
                    event_id="event-1",
                ),
                build_usage_event(
                    capability,
                    agent="codex",
                    usage_mode="pilot",
                    outcome="success",
                    assessment="mixed",
                    event_id="event-2",
                ),
                build_usage_event(
                    capability,
                    agent="hermes",
                    usage_mode="pilot",
                    outcome="failure",
                    assessment="not_useful",
                    blocker="bad_output",
                    event_id="event-3",
                ),
            ]
            with UsageStore(path) as store:
                for event in events:
                    store.append(event)
                metrics = store.metrics(capability_id="catalog-skill", capability_type="skill")

            self.assertEqual(metrics["events"], 3)
            self.assertEqual(metrics["outcomes"]["success"], 2)
            self.assertEqual(metrics["outcomes"]["failure"], 1)
            self.assertEqual(metrics["evidence_references"], 1)
            self.assertEqual(metrics["agents"], {"codex": 2, "hermes": 1})
            self.assertFalse(metrics["promotion_hint"]["candidate_for_manual_review"])
            self.assertIn("fewer_than_three_successful_events", metrics["promotion_hint"]["reasons"])
            self.assertFalse(metrics["privacy"]["stored_raw_task"])
            self.assertFalse(metrics["privacy"]["stored_raw_output"])
            json.dumps(metrics, ensure_ascii=False)

    def test_record_report_snapshots_current_card_and_empty_metrics_are_read_only(self) -> None:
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
            with CapabilityStore(root / "registry" / "capabilities.db") as store:
                store.rebuild(index_library(root))

            report = record_usage_report(
                root,
                capability_id="catalog-skill",
                capability_type="skill",
                agent="codex",
                usage_mode="execution",
                outcome="success",
                artifact_verification="yes",
                evidence_ref=".scratch/result.html",
                event_id="event-1",
            )
            self.assertTrue(report["changed"])
            self.assertEqual(report["capability"]["catalog_status"], "enabled")
            self.assertFalse((root / "task-output.md").exists())

            metrics = read_usage_metrics(root, capability_id="catalog-skill", capability_type="skill")
            self.assertEqual(metrics["events"], 1)
            self.assertEqual(metrics["artifact_verification"]["yes"], 1)

            empty_root = root / "empty"
            self.assertFalse((empty_root / "registry" / "usage.db").exists())
            empty = read_usage_metrics(empty_root)
            self.assertEqual(empty["events"], 0)
            self.assertFalse((empty_root / "registry" / "usage.db").exists())

    def test_update_preserves_old_feedback_version_and_source(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for n in (1, 2):
                with CapabilityStore(root / "registry/capabilities.db") as store:
                    store.rebuild([replace(make_capability(), version=f"{n}.0.0", source_id=f"source-{n}")])
                record_usage_report(root, capability_id="catalog-skill", capability_type="skill",
                    agent="sample-agent-a" if n == 1 else "sample-agent-b", usage_mode="pilot", outcome="success", event_id=f"v{n}")
            groups = read_usage_metrics(root)["promotion_hint"]["by_capability_version"]
            self.assertEqual({(g["capability_version"], g["source_id"]) for g in groups},
                             {("1.0.0", "source-1"), ("2.0.0", "source-2")})

    def test_evidence_reference_cannot_escape_relative_scope(self) -> None:
        with self.assertRaises(ValueError):
            build_usage_event(
                make_capability(),
                agent=None,
                usage_mode="inspection",
                outcome="failure",
                evidence_ref="../../private.txt",
            )


if __name__ == "__main__":
    unittest.main()
