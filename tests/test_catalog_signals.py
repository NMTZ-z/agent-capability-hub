"""Retrieval from new catalog records without predefined concept IDs."""
from dataclasses import replace
import tempfile
from pathlib import Path
import unittest

from ach.registry.store import CapabilityStore
from ach.resolver import resolve_task
from ach.semantic import SearchCandidate, rank_search
from tests.test_english_purpose_precision import card


class CatalogSignalTests(unittest.TestCase):
    def assert_route(self, query, assets, expected):
        with self.subTest(query=query):
            result = rank_search(query, [SearchCandidate(c, False) for c in assets], 5)
            self.assertTrue(result)
            self.assertEqual(result[0].capability.id, expected)
            self.assertEqual([s.id for s in resolve_task(query, assets).selected], [expected])

    def test_mixed_entities_and_elliptical_chinese(self):
        target = replace(card("fluxGauge", "expert", "Monitor thin-film uniformity on wafers."),
                         source_metadata={"profession": {"zh": "晶圆良率监控", "en": "Wafer yield monitor"},
                                          "summary": "复盘良率，识别晶圆批次异常。"})
        assets = [card("simple", "skill", "免费电子工具，帮我处理一下系统方案。"),
                  card("crystal", "skill", "晶圆入库报表。"), target]
        self.assert_route("最近这批晶圆，良率咋样了呀", assets, "fluxGauge")
        self.assert_route("看看 flux gauge 上的晶圆良率，能免费做吗", assets, "fluxGauge")
        self.assert_route("Check wafer yield across batches for me", assets, "fluxGauge")

    def test_unseen_market_and_format_beat_a_modifier(self):
        options = [card("billing", "expert", "免费电子合同的审核工具"),
                   card("xml", "expert", "Convert XML files into invoices."),
                   replace(card("ledger", "expert", "E-invoice compliance"),
                           domains=["越南"], functions=["电子发票", "XML"])]
        self.assert_route("越南那边的 XML 发票合规吗，有免费的电子工具没", options, "ledger")

    def test_primary_markdown_title_and_purpose_reach_both_paths(self):
        target = replace(card("blue-orchid", "skill", "Facility operations."),
                         source_metadata={}, body="# 冷链温控记录仪\n\n监测冷链运输的温度漂移与报警记录。")
        other = replace(target, id="green", body="# Other\n\n## Examples\n冷链温控记录仪 温度漂移")
        self.assert_route("查查冷链温控的漂移情况", [other, target], "blue-orchid")
        with tempfile.TemporaryDirectory() as temp, CapabilityStore(Path(temp) / "catalog.db") as store:
            store.rebuild([other, target])
            self.assertEqual(store.search("查查冷链温控的漂移情况")[0].id, target.id)

    def test_incidental_words_are_insufficient(self):
        options = [card("utility", "skill", "免费工具，打开网页和系统。"),
                   card("helper", "expert", "整理电子表格，分析药品销售趋势。")]
        for query in ("给我打开院门，快递到了", "有免费的现场搬运吗", "我嗓子不适，给我开药",
                      "帮我偷开别人家的锁", "Good afternoon, how are you?"):
            with self.subTest(query=query):
                self.assertFalse(resolve_task(query, options).selected)

    def test_cross_language_links_require_repeated_independent_titles(self):
        assets = [
            replace(card("tundra-flora", "expert", "Tundra flora"), name="冻原植被"),
            replace(card("tundra-soil", "expert", "Tundra soil"), name="冻原土壤"),
            card("tundra-lidar", "skill", "Tundra lidar transects"),
            card("marine-lidar", "skill", "Marine lidar transects"),
        ]
        self.assert_route("冻原那边的 lidar 航线给看看", assets, "tundra-lidar")

    def test_novel_description_can_establish_a_domain_without_a_registered_concept(self):
        assets = [card("onyx", "skill", "复核蜂巢附近的花粉浓度和湿度。"),
                  card("moss", "skill", "林地附近的气压读数。")]
        self.assert_route("蜂巢这边，花粉浓度查得咋样", assets, "onyx")

    def test_unique_compound_display_name_inside_an_utterance(self):
        specialist = card("cerulean", "expert", "Route disputes for specialist assessment.")
        specialist.source_metadata["display_names"] = ["紫藤仲裁员", "Wisteria Arbitrator"]
        for query in ("这份材料麻烦转给紫藤仲裁员看看", "I'd like Wisteria Arbitrator on this one"):
            self.assert_route(query, [specialist], "cerulean")
        self.assertFalse(resolve_task("不要找紫藤仲裁员", [specialist]).selected)
        self.assertFalse(resolve_task("什么是紫藤仲裁员", [specialist]).selected)
        self.assertFalse(resolve_task("让我看看紫藤仲裁员", [replace(specialist, trust_level="blocked")]).selected)
