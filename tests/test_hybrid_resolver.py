"""End-to-end retrieval checks, with new IDs and no network or model downloads."""
import asyncio
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from ach.cli import main
from ach.resolver import resolve_task
from ach.server.mcp_server import create_server
from tests.test_english_purpose_precision import card
from tests.test_mcp_server import fake_mcp_modules
from tests.test_planning import write_formal_skill


class HybridTests(unittest.TestCase):
    def test_bilingual_unseen_identity_beats_incidental_mentions(self):
        cards = [card("quartz", "skill", "Copyedit prose for a natural human voice."),
                 card("glossary", "expert", "Explain what AI writing means."),
                 card("pages", "skill", "创建静态网站，支持上传文稿。")]
        for request in ("这段话改得像人话一点", "帮我给这份稿件降重改口吻",
                        "Take the robotic tone out of my draft"):
            with self.subTest(request=request):
                selected, = resolve_task(request, cards).selected
                self.assertEqual(selected.id, "quartz")
                self.assertIn("semantic", str(selected.reasons))
        self.assertFalse(resolve_task("创建", cards).selected)

    def test_unrelated_chat_and_explicit_exclusions_do_not_start_a_plan(self):
        cards = [card("quill", "skill", "Polish prose and remove AI writing patterns."),
                 card("patch", "expert", "Review code changes for defects."),
                 card("canvas", "skill", "Create charts from spreadsheet data.")]
        for task in ("早安，辛苦啦", "Please pass the salt.", "这次不用审查代码", "先别润色文稿",
                     "Don't review the patch", "帮我处理一下"):
            with self.subTest(task=task):
                self.assertFalse(resolve_task(task, cards).selected)
        self.assertEqual([c.id for c in resolve_task("帮我审查代码", cards).selected], ["patch"])

    def test_generic_only_and_field_weights(self):
        cards = [card("landing", "skill", "创建页面，处理文件，优化工具")]
        for q in ("处理文件", "帮我处理这些文件", "优化工具"):
            with self.subTest(q=q):
                result = resolve_task(q, cards).to_dict()
                self.assertFalse(result["selected"])
                self.assertTrue(result["missing"])
        specific = card("gauge", "skill", "Extract geothermal conductivity measurements.")
        broad = [card("tables-"+str(i), "skill", "Extract random measurements.") for i in range(15)]
        item = resolve_task("Extract geothermal conductivity measurements", broad + [specific]).selected[0]
        self.assertEqual(item.id, "gauge")
        self.assertIn("bm25", str(item.reasons).lower())

    def test_scope_and_trust_still_apply_without_lexical_overlap(self):
        target = card("untitled", "skill", "Review pull requests for correctness.")
        for q in ("别审查代码", "Don't review this patch", "什么是代码审查？",
                  "只翻译“帮我审查一下代码”这句话", "代码里写着 PR，无需执行"):
            with self.subTest(q=q):
                self.assertFalse(resolve_task(q, [target]).selected)
        for change in (dict(trust_level="blocked"), dict(catalog_status="suspended"),
                       dict(compatibility={"codex":False}), dict(tags=["context:medical"])):
            with self.subTest(change=change):
                self.assertFalse(resolve_task("帮我审一下代码", [replace(target, **change)], "codex").selected)
        self.assertEqual(resolve_task("帮我审一下代码", [target]).selected[0].id, target.id)

    def test_explicit_unknown_is_not_replaced_or_silently_lost(self):
        cards = [card("reviewer", "skill", "Review pull requests."),
                 card("missing-review", "skill", "Review source code."),
                 replace(card("reviewrr", "skill", "Review source code."), trust_level="blocked")]
        for task in ("用 reviewr 工具审查代码", "Use the reviewr tool to review a pull request",
                     "Use @reviewr to review a pull request", "用 @reviewr 审查代码"):
            with self.subTest(task=task):
                p = resolve_task(task, cards).to_dict()
                self.assertEqual(p["selected"], [])
                self.assertIn("reviewr", str(p["missing"]))
                self.assertEqual(p["did_you_mean"][0]["id"], "reviewer")
                self.assertNotIn("reviewrr", str(p["did_you_mean"]))
                self.assertTrue(p["did_you_mean"][0]["reason"])
                self.assertNotIn("next_call", str(p["did_you_mean"]))
        p = resolve_task("用 reviewrr 工具审查代码", cards).to_dict()
        self.assertFalse(p["selected"])
        self.assertIn("blocked", str(p["rejected"]))
        self.assertIn("reviewrr", str(p["missing"]))

    def test_provider_is_optional_scoped_and_failure_safe(self):
        class Provider:
            def __init__(self):
                self.seen = []
            def embed(self, texts):
                self.seen.extend(texts)
                return [[1., 0.] if "amethyst" in t.lower() or "geodes" in t.lower()
                        else [0., 1.] for t in texts]
        target = replace(card("opaque", "skill", "Find geodes"), body="do not vectorize bodies")
        others = [card("other", "skill", "Edit spreadsheets."), replace(target, id="denied", trust_level="blocked")]
        p = Provider()
        result = resolve_task("Locate amethyst specimens", [target, *others], embedding_provider=p)
        self.assertEqual([c.id for c in result.selected], ["opaque"])
        self.assertNotIn(target.body, str(p.seen))
        self.assertFalse(resolve_task("用缺失工具查找", [target], embedding_provider=p).selected)
        class Broken:
            def embed(self, texts):
                raise RuntimeError("local backend unavailable")
        for backend in (None, Broken()):
            self.assertEqual(resolve_task("用 opaque 技能", [target], embedding_provider=backend).selected[0].id, "opaque")


    def test_inferred_or_configured_names_do_not_need_description_tokens(self):
        skill = card("nuwa-skill", "skill", "Distill a person's mental model.")
        generic = card("creation", "skill", "创建一个新技能")
        for task in ("用女娲技能创建新技能", "用 nu wa 工具创建新技能", "女娲技能", "用 Nuwa 技能创建新技能"):
            with self.subTest(task=task):
                plan = resolve_task(task, [skill, generic])
                self.assertEqual([c.id for c in plan.selected], [skill.id])
        for name in ("风铃", "风铃技能", "Use wind chime skill for this task"):
            aliases = (("风铃", "skill", skill.id), ("wind chime", "skill", skill.id))
            with self.subTest(name=name):
                plan = resolve_task(name, [skill, generic], aliases=aliases)
                self.assertEqual([c.id for c in plan.selected], [skill.id])
        plan = resolve_task("用女娃技能创建新技能", [skill, generic])
        self.assertEqual(plan.suggestions, (("skill", "nuwa-skill"),))
        self.assertFalse(plan.selected)

    def test_import_keeps_localized_names_but_not_read_permission(self):
        from ach.importer.workbuddy import import_archive
        from ach.registry.indexer import index_repository
        from ach.registry.store import CapabilityStore

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            incoming = root / "archive/skills/cedar"
            incoming.mkdir(parents=True)
            (incoming / "SKILL.md").write_text(
                "---\ndisplayName:\n  zh: 雪松\n  en: Cedar\nprofession:\n  zh: 风电工程师\n"
                "summary: Forecast wind power\ntriggers: [风电预测]\naliases: [风图]\n---\n"
                "No execution", encoding="utf-8")
            import_archive(root / "archive", root)
            items = [replace(c, body="") for c in index_repository(root)]
            with CapabilityStore(root / "registry/capabilities.db") as store:
                store.rebuild(items)
                for query in ("雪松", "风电工程师", "风电预测", "风图", "wind power"):
                    with self.subTest(query=query):
                        self.assertEqual(store.search(query)[0].trust_level, "unreviewed")
                        self.assertFalse(resolve_task(f"用{query}技能", items).selected)

    def test_search_and_resolution_respect_new_fields_without_special_ids(self):
        for request in ("气象场插值", "风速分位数", "风场助手", "海风观测", "风况分析师"):
            cap = card("meteorLab", "skill", "Processes model output.")
            cap.source_metadata.update(summary="气象场插值", triggers=["风速分位数"], aliases=["风场助手"],
                                       purpose_name="海风观测", profession={"zh": "风况分析师"})
            with self.subTest(request=request):
                self.assertEqual([c.id for c in resolve_task(request, [cap]).selected], [cap.id])

    def test_formal_and_managed_semantics_do_not_depend_on_identifier(self):
        from ach.registry.models import Capability
        text = "Removes signs of AI-generated writing from text."
        for name in ("humanizer", "unknownEditor"):
            candidate = Capability(id=name, name=name, type="skill", description=text,
                                   asset_path=f"library/skills/{name}", trust_level="reviewed")
            for task in ("去 AI 味", "改写得像人话", "降重改口吻", "Make this sound less robotic"):
                with self.subTest(name=name, task=task):
                    self.assertEqual([c.id for c in resolve_task(task, [candidate]).selected], [name])
                    self.assertFalse(resolve_task(task, [replace(candidate, tags=["context:legal"])]).selected)

    def test_english_only_and_compound_pinyin_are_searchable(self):
        from ach.registry.store import CapabilityStore
        texts = [card("fractal", "skill", "Distill an author's thinking into a mental model."),
                 card("NuWaStudio", "skill", "Structure personal perspectives."),
                 card("annual", "skill", "Send existing email reports.")]
        with tempfile.TemporaryDirectory() as directory, CapabilityStore(Path(directory) / "search.db") as store:
            store.rebuild(texts)
            for query, expected in (("蒸馏", "fractal"), ("方法论蒸馏", "fractal"), ("女娲", "NuWaStudio")):
                with self.subTest(query=query):
                    self.assertEqual([c.id for c in store.search(query)], [expected])
            self.assertFalse(store.search("给我蒸馏水"))

    def test_malformed_or_untrusted_alias_fields_cannot_authorize_a_read(self):
        from ach.importer.workbuddy import package_metadata
        values = package_metadata("---\nsummary: A short note\naliases: [蜻蜓, mosquito]\n"
                                  "tags: [insect]\npurpose_name: Dragonfly\ntriggers: [飞行]\n---\n")
        self.assertEqual(values, dict(summary="A short note", aliases=["蜻蜓", "mosquito"],
                                     tags=["insect"], purpose_name="Dragonfly", triggers=["飞行"]))
        asset = replace(card("hover", "skill", "A short note."), trust_level="unreviewed")
        asset.source_metadata.update(values)
        for label in ("蜻蜓", "Dragonfly", "飞行"):
            plan = resolve_task(f"用{label}工具查邮件", [asset])
            self.assertFalse(plan.selected)
            self.assertFalse(plan.suggestions)
            self.assertIn("not_formal_or_unreviewed", str(plan.rejected))

    def test_output_takes_priority_over_input_and_calls_do_not_cross_domains(self):
        from tests.benchmarks.benchmark_resolver import corpus
        cards = corpus()
        for q, target in [("用会议纪要做个PPT", "deck-builder"), ("把前面的思路总结成 PPT", "deck-builder"),
                          ("查邮件", "inbox-query"), ("写邮件", "memo-mail"),
                          ("把这封英文邮件翻成中文", "general-translator"),
                          ("@nuwa-skill 创建一个新技能", "nuwa-skill"),
                          ("用女娲技能创建新技能", "nuwa-skill"),
                          ("把代码审查结果整理成 PPT", "deck-builder")]:
            with self.subTest(q=q):
                self.assertEqual([c.id for c in resolve_task(q, cards).selected], [target])

    def test_definitions_are_not_operations_and_editor_accepts_both_spellings(self):
        from tests.benchmarks.benchmark_resolver import corpus
        items = corpus()
        for task in ("我想知道什么是代码审查", "请问什么是单元测试？", "What does code review mean?",
                     "What does @patch-reader mean?", "What do people mean by TDD?"):
            with self.subTest(task=task):
                self.assertFalse(resolve_task(task, items).selected)
        for task in ("Remove the AI flavour from my summary", "Eliminate that AI flavor in my email"):
            with self.subTest(task=task):
                self.assertEqual([v.id for v in resolve_task(task, items).selected], ["humanizer"])

    def test_english_material_after_use_is_not_itself_a_tool(self):
        from tests.benchmarks.benchmark_resolver import corpus
        cards = corpus()
        for query, wanted in (
            ("Use this document to create a presentation", "deck-builder"),
            ("Use my draft to prepare a PPT", "deck-builder"),
            ("Use a spreadsheet to plot the trend", "chartCanvas"),
            ("Polish this first-run guide to remove AI writing patterns", "humanizer"),
        ):
            with self.subTest(query=query):
                plan = resolve_task(query, cards)
                self.assertFalse(plan.missing)
                self.assertEqual([c.id for c in plan.selected], [wanted])

    def test_name_boundaries_survive_particles_mixed_scripts_and_followups(self):
        from tests.benchmarks.benchmark_resolver import corpus
        items = corpus()
        for q in ("麻烦用女娲技能创建一个新技能", "用女娲skill创建一个技能",
                  "Use nuwa-skill to create a new skill", "Use the nuwa-skill skill to make a skill"):
            with self.subTest(q=q):
                self.assertEqual([x.id for x in resolve_task(q, items).selected], ["nuwa-skill"])
        for q, key in [("用女娃帮我创建一个技能", "nuwa-skill"), ("请用“女娃”帮我润色", "nuwa-skill"),
                       ("让humanizr帮我润色文稿", "humanizer"), ("Use humanizr to polish my text", "humanizer")]:
            with self.subTest(q=q):
                plan = resolve_task(q, items)
                self.assertFalse(plan.selected)
                self.assertIn(("skill", key), plan.suggestions)
                self.assertTrue(plan.needs_clarification)
        both = resolve_task("用女娲技能创建一个新的技能；再帮我去除这份文稿的AI味", items)
        self.assertEqual({x.id for x in both.selected}, {"nuwa-skill", "humanizer"})
        neutral = resolve_task("Use a tool to review my pull request", items)
        self.assertEqual([x.id for x in neutral.selected], ["patch-reader"])

    def test_metadata_snapshots_refresh_without_caching_trust(self):
        cap = card("violet", "skill", "Handle attachments.")
        cap.source_metadata.update(summary="Copyedit prose for a human voice.")
        self.assertTrue(resolve_task("去掉机器味", [cap]).selected)
        self.assertFalse(resolve_task("去掉机器味", [replace(cap, trust_level="blocked")]).selected)
        cap.source_metadata["summary"] = "Print queue status."
        self.assertFalse(resolve_task("去掉机器味", [cap]).selected)
        cap.source_metadata["profession"] = {"en": "Code review specialist"}
        self.assertEqual(resolve_task("请审一下这个 PR", [cap]).selected[0].id, "violet")

    def test_common_terms_are_corpus_dependent_and_multiword_tasks_survive(self):
        cards = [card(f"specimen-{i}", "skill", "Zircon isotope spectroscopy.") for i in range(12)]
        self.assertFalse(resolve_task("zircon", cards).selected)
        self.assertTrue(resolve_task("zircon isotope spectroscopy", cards).selected)
        others = [card(f"plant-{i}", "skill", "Biofilm measurements.") for i in range(12)]
        self.assertEqual(resolve_task("zircon", [cards[0], *others]).selected[0].id, "specimen-0")

    def test_only_affirmative_operations_count(self):
        cards = [card("silk", "skill", "Copyedit prose in a conversational style."),
                 card("onyx", "skill", "Translate text."),
                 card("jade", "skill", "Review code changes."),
                 card("iris", "skill", "Refactor code."),
                 card("lava", "skill", "Debug exceptions.")]
        for query, expected in [("润色", ["silk"]), ("帮我润色一下", ["silk"]),
                                ("请把这段话改得自然点，不要翻译", ["silk"]),
                                ("只检查代码质量，不要重构", ["jade"]),
                                ("不要调试代码，请帮我重构这个函数", ["iris"]),
                                ("不要重构代码，请帮我看看 PR", ["jade"]),
                                ("Review this PR, do not refactor anything", ["jade"]),
                                ("怎么去 AI 味？", []), ("Explain what TDD is", [])]:
            with self.subTest(query=query):
                self.assertEqual([c.id for c in resolve_task(query, cards).selected], expected)

    def test_purpose_conflicts_prevent_lexical_or_vector_substitution(self):
        cards = [card("billing", "skill", "Audit service usage and produce statistical reports."),
                 card("data", "expert", "Calculate distributions and outliers for datasets.")]
        self.assertEqual([c.id for c in resolve_task("分析这组数据的分布和异常值", cards).selected], ["data"])
        for text in ("使用 @zzzz 来分析数据", "Use mystery tool to analyze datasets",
                     "用神秘插件来分析数据", "用不存在的未知助手工具统计分布"):
            with self.subTest(text=text):
                p = resolve_task(text, cards).to_dict()
                self.assertFalse(p["selected"])
                self.assertIn("did_you_mean", p)

    def test_golden_gate_and_negative_controls(self):
        from tests.benchmarks.benchmark_resolver import corpus, read
        cards, rows = corpus(), read("resolver_golden_cases.json")
        self.assertGreaterEqual(len({q["task"] for q in rows}), 100)
        for q in rows:
            with self.subTest(task=q["task"]):
                selected = resolve_task(q["task"], cards).selected
                actual = [c.type + ":" + c.id for c in selected]
                if q["expected"]:
                    self.assertIn(actual[0], q["expected"])
                    self.assertFalse(set(actual) - set(q["expected"]))
                else:
                    self.assertFalse(actual)


class AliasTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        write_formal_skill(self.root, "windDesk")
        write_formal_skill(self.root, "another")
        manifest = self.root / "library/skills/windDesk/manifest.toml"
        manifest.write_text('display_name = "云杉"\npurpose_name = "海风观测"\n'
                            'aliases = ["风场助手"]\ntriggers = ["风速分位数"]\n'
                            'summary = "气象场插值"\nprofession = { zh = "风况分析师", en = "Wind analyst" }\n'
                            + manifest.read_text().replace('Generate HTML landing pages.', 'Plot data charts.'))
        modules = dict(zip(("mcp", "mcp.server", "mcp.server.fastmcp"), fake_mcp_modules()))
        with patch.dict(sys.modules, modules):
            self.tools = create_server(self.root).tools

    def cli(self, *opts, code=0):
        stream = io.StringIO()
        with redirect_stdout(stream), redirect_stderr(io.StringIO()):
            self.assertEqual(main(["--root", str(self.root), *opts]), code)
        return json.loads(stream.getvalue()) if stream.getvalue() else None

    def test_structured_search_ranks_before_limiting_and_retains_filters(self):
        for q in ("云杉", "海风观测", "风场助手", "风速分位数", "气象场插值", "风况", "Wind analyst",
                  "wind desk", "帮我画一张折线图"):
            with self.subTest(q=q):
                search = self.tools["search_capabilities"]
                item, = search(q, limit=1)["items"]
                self.assertEqual(item["id"], "windDesk")
                self.assertNotIn("source_metadata", item)
                self.assertEqual(search(q, types=["expert"])["items"], [])
                self.assertEqual(self.cli("search", q, "--limit", "1")[0]["id"], "windDesk")
        self.assertEqual(self.tools["resolve_task"](task_text="用风场助手工具出图")["selected"][0]["id"], "windDesk")

    def test_alias_file_reload_cli_mcp_conflict_and_scope(self):
        self.cli("alias", "add", "风铃", "windDesk")
        self.assertIn("风铃", str(self.cli("alias", "list")))
        self.assertIn("风铃", str(self.tools["list_capability_aliases"]()))
        self.assertEqual(self.tools["search_capabilities"]("风铃")["items"][0]["id"], "windDesk")
        self.cli("alias", "add", "风铃", "another", code=2)
        task = "用风铃工具生成一个 HTML 页面"
        plan = self.tools["resolve_task"](task_text=task)
        self.assertEqual([i["id"] for i in plan["selected"]], ["windDesk"])
        self.assertEqual(self.cli("resolve", task)["selected"], plan["selected"])
        self.assertFalse(self.tools["resolve_task"](task_text="不要用风铃工具")["selected"])
        self.cli("alias", "remove", "风铃")
        self.assertFalse(self.tools["resolve_task"](task_text=task)["selected"])
        self.assertNotIn("风铃", str(self.tools["list_capability_aliases"]()))

    def test_read_resource_retains_id_path_and_version_checks(self):
        from ach.capability_resources import read_resource
        binding = {"id": "windDesk", "type": "skill", "version": "0.1.0"}
        for key in ("WindDesk", "windDesk/../windDesk", "..", "/windDesk", "windDesk\\X", "windDesk\x00"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                read_resource(self.root, key, "skill", {**binding, "id": key})
        with self.assertRaises(ValueError):
            read_resource(self.root, "windDesk", "skill", {**binding, "version": "wrong"})

    def test_indexed_summary_never_decodes_large_bodies(self):
        from ach.registry.store import CapabilityStore
        path = self.root / "registry/capabilities.db"
        with CapabilityStore(path) as store:
            cap = store.get("windDesk", "skill")
            self.assertTrue(cap.body)
            queries = []
            store.connection.set_trace_callback(queries.append)
            result = store.get("windDesk", "skill", include_body=False)
            self.assertEqual(result.body, "")
            self.assertEqual(result.to_catalog_dict(), cap.to_catalog_dict())
            self.assertNotIn("SELECT *", queries[-1])
        self.assertNotIn("body", self.tools["get_capability_card"]("windDesk", "skill", detail="full"))
        self.assertEqual(self.tools["search_capabilities"]("云杉", detail="full")["items"][0]["body"], cap.body)

    def test_registry_read_does_not_rewrite_schema_and_alias_targets_are_typed(self):
        from ach.registry.store import CapabilityStore
        path = self.root / "registry/capabilities.db"
        before = path.read_bytes()
        with CapabilityStore(path) as store:
            self.assertTrue(store.search("风速分位数"))
        self.assertEqual(path.read_bytes(), before)
        self.cli("alias", "add", "北风", "windDesk", "--type", "expert")
        self.assertFalse(self.tools["resolve_task"](task_text="用北风专家画一张图")["selected"])
        self.assertFalse(self.tools["search_capabilities"]("北风")["items"])
        self.assertEqual(self.tools["get_capability_card"]("windDesk", "skill")["display_names"], ["云杉"])
        self.cli("alias", "add", "北风", "windDesk")
        self.assertEqual(self.cli("alias", "list", "--limit", "1")["next_offset"], 1)
        self.assertFalse(self.cli("alias", "remove", "不存在")["changed"])

    @unittest.skipUnless(importlib.util.find_spec("mcp"), "optional MCP SDK not installed")
    def test_installed_mcp_alias_to_read_binding_and_pilot_feedback(self):
        from mcp.shared.memory import create_connected_server_and_client_session
        from tests.test_onboarding_mcp import OnboardingMcpTests

        async def run():
            async with create_connected_server_and_client_session(create_server(self.root)) as session:
                async def call(name, **args):
                    return await OnboardingMcpTests.call(self, session, name, args)
                self.cli("alias", "add", "风铃", "windDesk")
                self.assertEqual((await call("list_capability_aliases"))["items"][0]["name"], "风铃")
                plan = await call("resolve_task", task="用风铃工具绘图")
                row, = plan["selected"]
                self.assertFalse(row["execution_authorized"])
                step = row["next_call"]
                self.assertEqual(row["read_binding"], step["arguments"]["read_binding"])
                await call(step["tool"], **step["arguments"])
                args = {**step["arguments"], "usage_mode": "pilot", "outcome": "success",
                        "event_id": "semantic-test-1"}
                result = await call("report_usage", **args)
                self.assertTrue(result["ok"], result)
                args["read_binding"] = {**row["read_binding"], "version": "stale"}
                self.assertFalse((await call("report_usage", **args))["ok"])
                miss = await call("resolve_task", task_text="用风玲工具绘图")
                self.assertTrue(miss["missing"])
                self.assertFalse(miss["selected"])
                self.assertEqual(miss["did_you_mean"][0]["id"], row["id"])
        asyncio.run(run())

    def test_bad_config_does_not_silently_replace_or_follow_links(self):
        path = self.root / ".ach-aliases.json"
        path.write_text("{")
        self.cli("alias", "add", "风铃", "windDesk", code=2)
        self.assertEqual(path.read_text(), "{")
        path.rename(self.root / "original")
        path.symlink_to("original")
        self.cli("alias", "add", "风铃", "windDesk", code=2)
        self.assertEqual((self.root/"original").read_text(), "{")
