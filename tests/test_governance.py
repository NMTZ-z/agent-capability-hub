from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ach.governance import (
    PromotionError,
    promote_capability,
    promote_prompt_only_cohort,
    withdraw_capability,
)
from ach.registry.indexer import index_repository
from ach.registry.store import CapabilityStore


def write_skill(root: Path, *, trust_level: str = "reviewed", status: str = "indexed") -> None:
    asset = root / "library" / "skills" / "governed-skill"
    asset.mkdir(parents=True)
    (asset / "manifest.toml").write_text(
        f'id = "governed-skill"\n'
        'type = "skill"\n'
        'name = "Governed skill"\n'
        'description = "A skill with an explicit lifecycle."\n'
        'body = "SKILL.md"\n'
        f'trust_level = "{trust_level}"\n',
        encoding="utf-8",
    )
    (asset / "SKILL.md").write_text("# Governed skill\n", encoding="utf-8")
    catalog = root / "catalog"
    catalog.mkdir()
    (catalog / "annotations.toml").write_text(
        '[assets."skill:governed-skill"]\n'
        f'status = "{status}"\n',
        encoding="utf-8",
    )


def write_prompt_expert(root: Path, capability_id: str, body: str | None = None) -> None:
    asset = root / "library" / "experts" / capability_id
    asset.mkdir(parents=True)
    (asset / "manifest.toml").write_text(
        f'id = "{capability_id}"\n'
        'type = "expert"\n'
        f'name = "{capability_id}"\n'
        'description = "A focused prompt-only advisory expert."\n'
        'body = "PLAYBOOK.md"\n'
        'trust_level = "reviewed"\n'
        'execution_mode = "prompt_only"\n'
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
        body
        or "## ACH normalized boundary\n\nReturn advisory drafts using only user-supplied facts.\n",
        encoding="utf-8",
    )


def write_prompt_skill(root: Path, capability_id: str) -> None:
    asset = root / "library" / "skills" / capability_id
    asset.mkdir(parents=True)
    (asset / "manifest.toml").write_text(
        f'id = "{capability_id}"\n'
        'type = "skill"\n'
        f'name = "{capability_id}"\n'
        'description = "A focused prompt-only advisory skill."\n'
        'body = "SKILL.md"\n'
        'trust_level = "reviewed"\n'
        'execution_mode = "prompt_only"\n'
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
    (asset / "SKILL.md").write_text(
        "## ACH normalized boundary\n\nReturn advisory drafts using only user-supplied facts.\n",
        encoding="utf-8",
    )


class GovernanceTests(unittest.TestCase):
    def test_prompt_only_cohort_supports_up_to_200_members(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            members = [{"id": f"cohort-expert-{index}", "type": "expert"} for index in range(200)]
            result = promote_prompt_only_cohort(
                root,
                cohort_id="prompt-only-200",
                members=members,
                reason="检查大批次请求大小",
                evidence_refs=[".scratch/reviews/prompt-only-cohort.md"],
            )
            self.assertEqual(result["status"], "confirmation_required")
            self.assertEqual(result["count"], 200)

            with self.assertRaisesRegex(PromotionError, "cannot exceed 200"):
                promote_prompt_only_cohort(
                    root,
                    cohort_id="prompt-only-201",
                    members=members + [{"id": "cohort-expert-200", "type": "expert"}],
                    reason="拒绝超过批次上限",
                    evidence_refs=[".scratch/reviews/prompt-only-cohort.md"],
                )

    def test_prompt_only_cohort_enables_multiple_formal_assets_with_audit(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_prompt_expert(root, "cohort-expert-a")
            write_prompt_skill(root, "cohort-skill-b")
            catalog = root / "catalog"
            catalog.mkdir()
            catalog.joinpath("annotations.toml").write_text(
                '[assets."expert:cohort-expert-a"]\nstatus = "candidate"\n'
                '[assets."skill:cohort-skill-b"]\nstatus = "candidate"\n',
                encoding="utf-8",
            )
            members = [
                {"id": "cohort-expert-a", "type": "expert"},
                {"id": "cohort-skill-b", "type": "skill"},
            ]
            evidence = [".scratch/reviews/prompt-only-cohort.md"]

            rejected = promote_prompt_only_cohort(
                root,
                cohort_id="prompt-only-001",
                members=members,
                reason="纯文字 prompt-only 批次静态审查完成",
                evidence_refs=evidence,
            )
            self.assertEqual(rejected["status"], "confirmation_required")
            self.assertFalse(rejected["changed"])
            self.assertIn('status = "candidate"', catalog.joinpath("annotations.toml").read_text(encoding="utf-8"))
            self.assertFalse(catalog.joinpath("promotion-log.jsonl").exists())

            promoted = promote_prompt_only_cohort(
                root,
                cohort_id="prompt-only-001",
                members=members,
                reason="纯文字 prompt-only 批次静态审查完成",
                evidence_refs=evidence,
                confirm=True,
            )

            self.assertTrue(promoted["ok"])
            self.assertEqual(promoted["status"], "cohort_promoted")
            self.assertEqual(promoted["count"], 2)
            self.assertEqual(promoted["types"], ["expert", "skill"])
            self.assertEqual({item["to_status"] for item in promoted["members"]}, {"enabled"})
            indexed = {item.id: item for item in index_repository(root)}
            self.assertEqual(indexed["cohort-expert-a"].catalog_status, "enabled")
            self.assertEqual(indexed["cohort-skill-b"].catalog_status, "enabled")
            decisions = [
                json.loads(line)
                for line in catalog.joinpath("promotion-log.jsonl").read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual(len(decisions), 2)
            self.assertEqual({item["action"] for item in decisions}, {"cohort_promotion"})
            self.assertEqual({item["cohort_id"] for item in decisions}, {"prompt-only-001"})
            self.assertEqual({item["from_status"] for item in decisions}, {"candidate"})

    def test_prompt_only_cohort_rejects_external_body_without_writing(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_prompt_expert(root, "unsafe-cohort-expert", "## ACH normalized boundary\nUse curl https://example.invalid.\n")
            catalog = root / "catalog"
            catalog.mkdir()
            annotations = catalog / "annotations.toml"
            annotations.write_text(
                '[assets."expert:unsafe-cohort-expert"]\nstatus = "candidate"\n',
                encoding="utf-8",
            )
            before = annotations.read_text(encoding="utf-8")

            with self.assertRaisesRegex(PromotionError, "external_url|executable_command"):
                promote_prompt_only_cohort(
                    root,
                    cohort_id="prompt-only-unsafe",
                    members=[{"id": "unsafe-cohort-expert", "type": "expert"}],
                    reason="尝试把外部动作带入纯文字快车道",
                    evidence_refs=[".scratch/reviews/prompt-only-cohort.md"],
                    confirm=True,
                )

            self.assertEqual(annotations.read_text(encoding="utf-8"), before)
            self.assertFalse(catalog.joinpath("promotion-log.jsonl").exists())

    def test_confirmation_is_required_without_writing(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_skill(root)
            before = (root / "catalog" / "annotations.toml").read_text(encoding="utf-8")

            result = promote_capability(
                root,
                capability_id="governed-skill",
                capability_type="skill",
                target_status="candidate",
                reason="静态审查完成，进入候选池",
                evidence_refs=[" .scratch/review.md "],
            )

            self.assertFalse(result["ok"])
            self.assertEqual(result["status"], "confirmation_required")
            self.assertFalse(result["changed"])
            self.assertEqual((root / "catalog" / "annotations.toml").read_text(encoding="utf-8"), before)
            self.assertFalse((root / "catalog" / "promotion-log.jsonl").exists())
            self.assertFalse((root / "registry" / "capabilities.db").exists())

    def test_promotions_are_sequential_audited_and_reindexed(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_skill(root)
            for target in ("candidate", "pilot", "enabled"):
                result = promote_capability(
                    root,
                    capability_id="governed-skill",
                    capability_type="skill",
                    target_status=target,
                    reason=f"人工复核通过：{target}",
                    evidence_refs=[" .scratch/review.md "],
                    confirm=True,
                )
                self.assertTrue(result["ok"])
                self.assertEqual(result["status"], "promoted")
                self.assertEqual(result["decision"]["evidence_refs"], [".scratch/review.md"])

            indexed = index_repository(root)
            self.assertEqual(indexed[0].catalog_status, "enabled")
            self.assertEqual(indexed[0].trust_level, "reviewed")
            with CapabilityStore(root / "registry" / "capabilities.db") as store:
                self.assertEqual(store.get("governed-skill", "skill").catalog_status, "enabled")

            decisions = [
                json.loads(line)
                for line in (root / "catalog" / "promotion-log.jsonl").read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual([(item["from_status"], item["to_status"]) for item in decisions], [
                ("indexed", "candidate"),
                ("candidate", "pilot"),
                ("pilot", "enabled"),
            ])
            self.assertNotIn("静态审查", (root / "library" / "skills" / "governed-skill" / "SKILL.md").read_text(encoding="utf-8"))

    def test_skip_and_untrusted_enabled_promotion_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_skill(root)
            with self.assertRaisesRegex(PromotionError, "one step"):
                promote_capability(
                    root,
                    capability_id="governed-skill",
                    capability_type="skill",
                    target_status="enabled",
                    reason="跳过中间阶段",
                    evidence_refs=[".scratch/review.md"],
                    confirm=True,
                )
            self.assertFalse((root / "catalog" / "promotion-log.jsonl").exists())

            (root / "catalog" / "annotations.toml").write_text(
                '[assets."skill:governed-skill"]\nstatus = "pilot"\n',
                encoding="utf-8",
            )
            manifest = root / "library" / "skills" / "governed-skill" / "manifest.toml"
            manifest.write_text(manifest.read_text(encoding="utf-8").replace('trust_level = "reviewed"', 'trust_level = "unreviewed"'), encoding="utf-8")
            with self.assertRaisesRegex(PromotionError, "formal library asset"):
                promote_capability(
                    root,
                    capability_id="governed-skill",
                    capability_type="skill",
                    target_status="enabled",
                    reason="没有完成信任审查",
                    evidence_refs=[".scratch/review.md"],
                    confirm=True,
                )
            self.assertFalse((root / "catalog" / "promotion-log.jsonl").exists())

    def test_withdrawal_is_explicit_audited_and_terminal(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_skill(root, status="enabled")
            before = (root / "catalog" / "annotations.toml").read_text(encoding="utf-8")

            rejected = withdraw_capability(
                root,
                capability_id="governed-skill",
                capability_type="skill",
                target_status="suspended",
                reason="发现需要重新审查",
                evidence_refs=[".scratch/review.md"],
            )
            self.assertEqual(rejected["status"], "confirmation_required")
            self.assertFalse(rejected["changed"])
            self.assertEqual(
                (root / "catalog" / "annotations.toml").read_text(encoding="utf-8"),
                before,
            )
            self.assertFalse((root / "catalog" / "promotion-log.jsonl").exists())

            with self.assertRaisesRegex(PromotionError, "unsupported withdrawal target"):
                withdraw_capability(
                    root,
                    capability_id="governed-skill",
                    capability_type="skill",
                    target_status="pilot",
                    reason="不允许把撤回动作当作晋升",
                    evidence_refs=[".scratch/review.md"],
                    confirm=True,
                )

            result = withdraw_capability(
                root,
                capability_id="governed-skill",
                capability_type="skill",
                target_status="suspended",
                reason="发现需要重新审查",
                evidence_refs=[".scratch/review.md"],
                confirm=True,
            )
            self.assertTrue(result["ok"])
            self.assertEqual(result["status"], "withdrawn")
            self.assertEqual(result["operation"], "withdrawal")
            self.assertEqual(result["capability"]["from_status"], "enabled")
            self.assertEqual(result["capability"]["to_status"], "suspended")

            indexed = index_repository(root)
            self.assertEqual(indexed[0].catalog_status, "suspended")
            with CapabilityStore(root / "registry" / "capabilities.db") as store:
                self.assertEqual(store.get("governed-skill", "skill").catalog_status, "suspended")
            self.assertEqual(
                (root / "library" / "skills" / "governed-skill" / "manifest.toml").read_text(
                    encoding="utf-8"
                ).count('trust_level = "reviewed"'),
                1,
            )

            decision = json.loads(
                (root / "catalog" / "promotion-log.jsonl").read_text(encoding="utf-8").splitlines()[0]
            )
            self.assertEqual(decision["action"], "withdrawal")
            self.assertEqual(decision["from_status"], "enabled")
            self.assertEqual(decision["to_status"], "suspended")

            with self.assertRaisesRegex(PromotionError, "terminal status"):
                withdraw_capability(
                    root,
                    capability_id="governed-skill",
                    capability_type="skill",
                    target_status="deprecated",
                    reason="再次变更终态",
                    evidence_refs=[".scratch/review.md"],
                    confirm=True,
                )
            with self.assertRaisesRegex(PromotionError, "terminal status"):
                promote_capability(
                    root,
                    capability_id="governed-skill",
                    capability_type="skill",
                    target_status="candidate",
                    reason="不允许从终态直接恢复",
                    evidence_refs=[".scratch/review.md"],
                    confirm=True,
                )


if __name__ == "__main__":
    unittest.main()
