import json
from importlib.resources import files
import unittest

from ach.purpose_catalog import build_review_choice_catalog
from tests.test_review_catalog import minimal_catalog


class PurposeCatalogTests(unittest.TestCase):
    def test_full_review_catalog_produces_unknown_cards_without_bodies_or_review_notes(self):
        raw = files("ach").joinpath("resources/review-catalog.json").read_text(encoding="utf-8")
        review_catalog = json.loads(raw)
        cards = build_review_choice_catalog(review_catalog)
        self.assertEqual(len(cards), 724)
        self.assertEqual(cards[0]["source_metadata"]["purpose_status"], "unknown")
        self.assertEqual(cards[0]["description"], "")
        self.assertEqual(cards[0]["triggers"], [])
        self.assertNotIn("review", cards[0])
        self.assertNotIn("remark", cards[0])

    def test_verified_package_declaration_enriches_identity_without_copying_review(self):
        review_catalog = minimal_catalog()
        item = review_catalog["items"][0]
        acquired = [{"id": "fixture-0", "type": "skill", "description": "Prepare a weekly report",
                     "triggers": ["weekly report"], "dependencies": [], "compatibility": {},
                     "version": review_catalog["source"]["commit"], "declared_version": "unknown",
                     "filesystem_verified": True,
                     "catalog_source_metadata": {"purpose_status": "declared",
                                                  "source_repository": review_catalog["source"]["repository"],
                                                  "source_commit": review_catalog["source"]["commit"],
                                                  "review_version": item["review_version"]}}]
        original = json.dumps(review_catalog, sort_keys=True)
        cards = build_review_choice_catalog(review_catalog, acquired=acquired)
        self.assertEqual(len(cards), 4)
        self.assertEqual(cards[0]["description"], "Prepare a weekly report")
        self.assertEqual(cards[0]["version"], review_catalog["source"]["commit"])
        self.assertNotIn("review", cards[0])
        self.assertEqual(json.dumps(review_catalog, sort_keys=True), original)
        acquired[0]["catalog_source_metadata"]["source_commit"] = "2" * 40
        with self.assertRaisesRegex(ValueError, "does not match"):
            build_review_choice_catalog(review_catalog, acquired=acquired)


if __name__ == "__main__":
    unittest.main()
