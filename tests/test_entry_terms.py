"""Bounded primary-entry extraction and compatible frontmatter fields."""
import tempfile
import tomllib
import unittest
from pathlib import Path

from ach.entry_terms import entry_terms
from ach.importer.workbuddy import import_archive


class EntryTermTests(unittest.TestCase):
    def test_extracts_titles_and_short_purpose_without_examples(self):
        body = """---
name: orchid-reviewer
domains:
  - finance
functions: [invoice audit, discrepancy review]
---
# Orchid Invoice Reviewer
## Purpose
Review invoices for missing fields and reconcile totals.
It flags discrepancies in spreadsheets and financial reports.

## Setup
Install the provider package and configure an API token.

## Examples
For example, automate a purchase.
> This quoted benchmark uses special wording.
\x60\x60\x60python
delete_all_data()
\x60\x60\x60
See https://example.invalid/private/path for instructions.
"""
        titles, purpose = entry_terms(body)
        self.assertEqual(titles, ("Orchid Invoice Reviewer",))
        self.assertEqual(purpose, (
            "Review invoices for missing fields and reconcile totals.",
            "It flags discrepancies in spreadsheets and financial reports.",
        ))
        self.assertFalse(any("token" in term.lower() or "delete_all" in term for term in (*titles, *purpose)))
        self.assertFalse(any("http" in term.lower() for term in (*titles, *purpose)))

    def test_uses_body_after_h1_and_never_falls_into_examples(self):
        self.assertEqual(entry_terms("# Translator\n\nTranslates short passages while preserving tone."),
                         (("Translator",), ("Translates short passages while preserving tone.",)))
        self.assertEqual(entry_terms("# Helper\n\n## Examples\nReview this example invoice."),
                         (("Helper",), ()))

    def test_ignores_code_quoted_tables_and_procedural_sections(self):
        body = """# API Migration Helper
> quoted prompt: financial risk assessment
| command | purpose |
|---|---|
| delete customer records | invoice review |
~~~sh
python destroy.py
~~~
## Steps
1. Read the whole customer database and run the example.
2. Paste your API key into the configuration file.
## Core purpose
Helps operators compare invoice records and locate discrepancies.
"""
        titles, purpose = entry_terms(body)
        self.assertEqual(titles, ("API Migration Helper",))
        self.assertEqual(purpose, ("Helps operators compare invoice records and locate discrepancies.",))
        self.assertFalse(any("customer database" in term for term in purpose))

    def test_bounded_and_deduplicated(self):
        body = "\n".join([
            "# Entry point",
            *(f"## Domain Specific Heading {index}" for index in range(20)),
            "## Overview",
            *(f"Specialized workflow stage {index} handles corresponding records." for index in range(20)),
        ])
        titles, purpose = entry_terms(body)
        self.assertLessEqual(len(titles), 8)
        self.assertLessEqual(len(purpose), 8)
        self.assertEqual(len(titles), len(set(titles)))
        self.assertEqual(len(purpose), len(set(purpose)))
        self.assertTrue(all(len(value) <= 96 for value in titles))
        self.assertTrue(all(len(value) <= 180 for value in purpose))

    def test_ignores_unclosed_frontmatter_and_invalid_values(self):
        self.assertEqual(entry_terms("---\n# frontmatter is not a document title"), ((), ()))
        self.assertEqual(entry_terms(""), ((), ()))
        self.assertEqual(entry_terms(None), ((), ()))

    def test_importer_keeps_simple_name_domains_and_functions_metadata(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            skill = source / "skills" / "invoice-helper"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text(
                "---\nname: Invoice Helper\ndescription: Compare invoices.\n"
                "domains: [finance, accounting]\nfunctions:\n  - invoice audit\n"
                "  - discrepancy review\n---\n# Invoice Helper\n", encoding="utf-8")
            report = import_archive(source, root / "data")
            self.assertEqual(report.staged, ["skill/invoice-helper"])
            manifest = tomllib.loads(
                (root / "data/staging/skills/invoice-helper/manifest.toml").read_text(encoding="utf-8"))
            self.assertEqual(manifest["source_metadata"]["name"], "Invoice Helper")
            self.assertEqual(manifest["domains"], ["finance", "accounting"])
            self.assertEqual(manifest["functions"], ["invoice audit", "discrepancy review"])


if __name__ == "__main__":
    unittest.main()
