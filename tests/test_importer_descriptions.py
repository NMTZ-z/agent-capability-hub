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
