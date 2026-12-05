import contextlib
import io
import tempfile
import tomllib
import unittest
from pathlib import Path

from ach.cli import main


class WorkBuddyDescriptionTests(unittest.TestCase):
    def import_description(self, text: str) -> str:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "archive"
            skill = source / "skills" / "example"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text(text, encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["--root", str(root), "import-workbuddy", str(source)]), 0)
            manifest = root / "staging" / "skills" / "example" / "manifest.toml"
            return tomllib.loads(manifest.read_text(encoding="utf-8"))["description"]

    def import_manifest(self, text: str) -> dict:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "archive"
            skill = source / "skills" / "example"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text(text, encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["--root", str(root), "import-workbuddy", str(source)]), 0)
            return tomllib.loads((root / "staging" / "skills" / "example" / "manifest.toml").read_text())

    def test_import_keeps_declared_catalog_metadata_and_unknowns_explicit(self) -> None:
        manifest = self.import_manifest(
            "---\nname: example\ndescription: >-\n  Prepare weekly reports\n  from meeting notes.\n"
            "triggers:\n  - weekly report\n  - 周报\ndependencies: [python>=3.12]\n"
            "compatibility: [codex, hermes]\nversion: 2.0.0\n---\n# Guide\n"
        )
        self.assertEqual(manifest["description"], "Prepare weekly reports from meeting notes.")
        self.assertEqual(manifest["tags"], ["workbuddy", "imported", "weekly report", "周报"])
        self.assertEqual(manifest["dependencies"], ["python>=3.12"])
        self.assertEqual(manifest["compatibility"]["hosts"], ["codex", "hermes"])
        self.assertEqual(manifest["version"], "2.0.0")
        self.assertEqual(manifest["source_metadata"]["purpose_status"], "declared")
        self.assertEqual(manifest["source_metadata"]["declared_version"], "2.0.0")
        self.assertEqual(manifest["source_metadata"]["provenance_status"], "unknown")
        unknown = self.import_manifest("---\nname: example\n---\n# Guide\n")
        self.assertEqual(unknown["version"], "unknown")
        self.assertEqual(unknown["source_metadata"]["purpose_status"], "unknown")
        self.assertEqual(unknown["source_metadata"]["compatibility_status"], "unknown")

    def test_unsupported_yaml_shapes_do_not_become_function_metadata(self) -> None:
        manifest = self.import_manifest(
            "---\ndescription: &shared {use: [weekly, reports]}\n"
            "triggers: {primary: weekly-report}\ncompatibility: {codex: true}\n---\n# Guide\n"
        )
        self.assertEqual(manifest["description"], "")
        self.assertEqual(manifest["tags"], ["workbuddy", "imported"])
        self.assertEqual(manifest.get("compatibility", {}), {})
        self.assertEqual(manifest["source_metadata"]["purpose_status"], "unknown")

    def test_frontmatter_comments_and_unsupported_block_values_stay_bounded(self) -> None:
        valid = self.import_manifest(
            '---\ndescription: "Review # notes safely"\nversion: 2.0.0 # stable\n'
            'triggers:\n  - "weekly # report"\n---\n# Guide\n'
        )
        self.assertEqual(valid["description"], "Review # notes safely")
        self.assertEqual(valid["version"], "2.0.0")
        self.assertEqual(valid["tags"], ["workbuddy", "imported", "weekly # report"])

        comments = self.import_manifest("---\ndescription: null # no description\nversion: null # unknown\n---\n# Guide\n")
        self.assertEqual(comments["description"], "")
        self.assertEqual(comments["version"], "unknown")
        self.assertEqual(comments["source_metadata"]["purpose_status"], "unknown")

        mapped = self.import_manifest(
            "---\ndescription: >2\ntriggers:\n  - {primary: weekly report}\n"
            "dependencies:\n  - name: python\n---\n# Guide\n"
        )
        self.assertEqual(mapped["description"], "")
        self.assertEqual(mapped["tags"], ["workbuddy", "imported"])
        self.assertEqual(mapped["source_metadata"]["triggers_status"], "unknown")
        self.assertEqual(mapped["dependencies"], [])
        self.assertEqual(mapped["source_metadata"]["dependencies_status"], "unknown")
        self.assertEqual(mapped["source_metadata"]["purpose_status"], "unknown")

    def test_nested_block_trigger_sequence_stays_unknown(self) -> None:
        manifest = self.import_manifest("---\ndescription: Weekly reports\ntriggers:\n  - - weekly report\n---\n# Guide\n")
        self.assertEqual(manifest["tags"], ["workbuddy", "imported"])
        self.assertEqual(manifest["source_metadata"]["triggers_status"], "unknown")

    def test_empty_mapping_block_trigger_stays_unknown(self) -> None:
        manifest = self.import_manifest("---\ndescription: Weekly reports\ntriggers:\n  - name:\n---\n# Guide\n")
        self.assertEqual(manifest["tags"], ["workbuddy", "imported"])
        self.assertEqual(manifest["source_metadata"]["triggers_status"], "unknown")

    def test_plain_apostrophe_does_not_suppress_trailing_comment(self) -> None:
        manifest = self.import_manifest("---\ndescription: user's notes # metadata comment\n---\n# Guide\n")
        self.assertEqual(manifest["description"], "user's notes")

    def test_double_quoted_description_unescapes_quote_and_keeps_hash(self) -> None:
        manifest = self.import_manifest(
            '---\ndescription: "Write \\"weekly\\" reports # clearly" # trailing comment\n---\n# Guide\n'
        )
        self.assertEqual(manifest["description"], 'Write "weekly" reports # clearly')

    def test_single_quoted_description_doubles_apostrophe_and_keeps_hash(self) -> None:
        manifest = self.import_manifest(
            '---\ndescription: \'children\'\'s "weekly" report # literal\' # trailing comment\n---\n# Guide\n'
        )
        self.assertEqual(manifest["description"], 'children\'s "weekly" report # literal')

    def test_flow_lists_keep_quoted_hash_and_declare_each_metadata_field(self) -> None:
        manifest = self.import_manifest(
            '---\ntriggers: ["weekly # report", \'action items\'] # trailing comment\n'
            'dependencies: [python>=3.12, "docutils>=0.20"]\n'
            'compatibility: [\'codex\', "hermes"]\nversion: "2.1.0" # stable\n---\n# Guide\n'
        )
        self.assertEqual(manifest["tags"], ["workbuddy", "imported", "weekly # report", "action items"])
        self.assertEqual(manifest["dependencies"], ["python>=3.12", "docutils>=0.20"])
        self.assertEqual(manifest["compatibility"]["hosts"], ["codex", "hermes"])
        self.assertEqual(manifest["version"], "2.1.0")

    def test_folded_description_is_readable_and_stops_at_next_key(self) -> None:
        description = self.import_description(
            "---\nname: example\ndescription: >-\n"
            "  Review primary evidence\n  and record uncertainty.\n"
            "version: 1.0.0\n---\n# Body\n"
        )
        self.assertEqual(description, "Review primary evidence and record uncertainty.")

    def test_literal_description_preserves_lines_and_indentation(self) -> None:
        description = self.import_description(
            "---\ndescription: |-\n"
            "  First line.\n    Indented detail.\n  Last line.\n"
            "---\n# Body\n"
        )
        self.assertEqual(description, "First line.\n  Indented detail.\nLast line.")

    def test_chomping_and_folded_paragraphs(self) -> None:
        examples = [
            (">", "  First.\n  Second.\n", "First. Second.\n"),
            ("|-", "  First.\n  Second.\n", "First.\nSecond."),
            ("|", "  First.\n  Second.\n\n", "First.\nSecond.\n"),
            ("|+", "  First.\n\n\n", "First.\n\n\n"),
            (">- # a header comment", "  First.\n  Second.\n\n  Last.\n", "First. Second.\nLast."),
            (">-", "  First.\n    Detail.\n\n  Last.\n", "First.\n  Detail.\n\nLast."),
            (">-", "\n  First.\n", "\nFirst."),
        ]
        for marker, content, expected in examples:
            with self.subTest(marker=marker, content=content):
                self.assertEqual(self.import_description("---\ndescription: " + marker + "\n" + content + "---\n"), expected)

    def test_single_line_descriptions_keep_existing_values(self) -> None:
        for value in ["Review source evidence.", '"Review source evidence."', "'Review source evidence.'"]:
            with self.subTest(value=value):
                self.assertEqual(self.import_description("---\ndescription: " + value + "\n---\n"), "Review source evidence.")

    def test_description_is_only_read_inside_closed_frontmatter(self) -> None:
        examples = [
            "---\nname: example\n---\ndescription: Body content.\n",
            "---\ndescription: Unterminated metadata.\n",
            "----\ndescription: Invalid opening.\n---\n",
            "---\ndescription:\nversion: 1.0.0\n---\n",
            "---\ndescription: >-\nversion: 1.0.0\n---\n",
        ]
        for text in examples:
            with self.subTest(text=text):
                self.assertEqual(self.import_description(text), "")

    def test_indented_delimiter_is_literal_content(self) -> None:
        self.assertEqual(self.import_description("---\ndescription: |-\n  Before.\n  ---\n  After.\n---\n"), "Before.\n---\nAfter.")

    def test_unicode_line_separator_is_not_a_metadata_line_break(self) -> None:
        self.assertEqual(self.import_description("---\ndescription: Before\u2028after.\n---\n"), "Before\u2028after.")

    def test_description_control_characters_produce_valid_toml(self) -> None:
        self.assertEqual(self.import_description("---\ndescription: A\tB\x7fC\n---\n"), "A\tB\x7fC")


if __name__ == "__main__":
    unittest.main()
