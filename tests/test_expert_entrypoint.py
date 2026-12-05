"""Self-authored fixtures only: guidance selection, no source execution/admission."""
import json
from pathlib import Path
import tempfile
import unittest
from ach.importer.workbuddy import _find_expert_body, import_archive
from ach.package_review import inspect_package
from ach.reviewed_library import ReviewedLibrary

class ExpertEntrypointTests(unittest.TestCase):
    def fixture(self, root, metadata=None):
        source=root/'team';(source/'agents').mkdir(parents=True)
        for name in ('architect','lead'):
            (source/'agents'/f'{name}.md').write_text(f'# {name}\nSelf-authored guidance, return text only.\n')
        if metadata is not None:
            (source/'.codebuddy-plugin').mkdir()
            (source/'.codebuddy-plugin/plugin.json').write_text(json.dumps(metadata))
        return source

    def test_declared_lead_matches_inventory_and_prepare(self):
        with tempfile.TemporaryDirectory() as t:
            root=Path(t);s=self.fixture(root,{'agentName':'lead','teamInfo':{'leadAgent':'lead'}})
            self.assertEqual(_find_expert_body(s),s/'agents/lead.md')
            packet=inspect_package(s,capability_type='expert')
            self.assertEqual(packet['entry_file'],'agents/lead.md');self.assertEqual(packet['inventory_issues'],[])
            service=ReviewedLibrary(root/'home');result=service.prepare(s,'expert')
            self.assertFalse(result['execution_authorized']);self.assertFalse(result['formal_library_entry'])
            self.assertEqual(service._metadata(result['import_id'])['entry_file'],'source/agents/lead.md')

    def test_manifest_precedes_conflicting_plugin(self):
        with tempfile.TemporaryDirectory() as t:
            root=Path(t);s=self.fixture(root,{'agentName':'missing'})
            (s/'manifest.toml').write_text('body = "agents/architect.md"\n')
            self.assertEqual(_find_expert_body(s),s/'agents/architect.md')
            self.assertEqual(inspect_package(s,capability_type='expert')['entry_file'],'agents/architect.md')
            service=ReviewedLibrary(root/'home');r=service.prepare(s,'expert')
            self.assertEqual(service._metadata(r['import_id'])['entry_file'],'source/agents/architect.md')

    def test_supported_agents_shapes(self):
        for agents in ('./agents/', ['./agents/architect.md','./agents/lead.md'], './agents/lead.md'):
            with self.subTest(agents=agents), tempfile.TemporaryDirectory() as t:
                s=self.fixture(Path(t),{'agentName':'lead','agents':agents})
                self.assertEqual(_find_expert_body(s),s/'agents/lead.md')

    def test_chinese_named_expert_is_available_through_public_package_inspection(self):
        with tempfile.TemporaryDirectory() as t:
            name = '中文-专家'
            source = self.fixture(Path(t), {'agentName': name, 'agents': [f'./agents/{name}.md']})
            (source / 'agents' / f'{name}.md').write_text('# Synthetic Chinese guidance\n', encoding='utf-8')

            packet = inspect_package(source, capability_type='expert')

            self.assertEqual(packet['entry_file'], f'agents/{name}.md')
            self.assertEqual(packet['inventory_issues'], [])

    def test_unnamed_unique_explicit_file_is_unambiguous(self):
        for agents in ("./agents/lead.md", ["./agents/lead.md"]):
            with self.subTest(agents=agents), tempfile.TemporaryDirectory() as t:
                s=self.fixture(Path(t), {"agents":agents})
                self.assertEqual(_find_expert_body(s),s/"agents/lead.md")
                self.assertEqual(inspect_package(s,capability_type="expert")["entry_file"],"agents/lead.md")

    def test_explicit_bad_selectors_never_fallback(self):
        for meta in (
            {'agentName':'../lead'}, {'agentName':'../中文'}, {'agentName':'中文/lead'},
            {'agentName':'中文\\lead'}, {'agentName':'中文\nlead'}, {'agentName':'missing'},
            {'agentName':'lead','teamInfo':{'leadAgent':'architect'}},
            {'agentName':'lead','agents':'../agents'},
            {'agentName':'lead','agents':['agents/lead.md','./agents/lead.md']},
            {'agentName':None}, {'agents':['agents/lead.md','agents/architect.md']},
            {'agents':'../agents'}, {'agents':None},
        ):
            with self.subTest(meta=meta), tempfile.TemporaryDirectory() as t:
                root=Path(t);s=self.fixture(root,meta);(s/'PLAYBOOK.md').write_text('Do not select fallback')
                with self.assertRaises(ValueError):_find_expert_body(s)
                p=inspect_package(s,capability_type='expert');self.assertTrue(p['inventory_issues'])
                r=ReviewedLibrary(root/'home').prepare(s,'expert');self.assertEqual(r['status'],'needs_source')

    def test_ambiguous_legacy_rejected_single_file_retained(self):
        with tempfile.TemporaryDirectory() as t:
            s=self.fixture(Path(t))
            with self.assertRaises(ValueError):_find_expert_body(s)
            (s/'agents/architect.md').unlink()
            self.assertEqual(_find_expert_body(s),s/'agents/lead.md')
            (s/'PLAYBOOK.md').write_text('Legacy playbook')
            self.assertEqual(_find_expert_body(s),s/'PLAYBOOK.md')

    def test_symlinked_directory_and_metadata_rejected(self):
        for member in ('agents','.codebuddy-plugin'):
            with self.subTest(member=member),tempfile.TemporaryDirectory() as t:
                root=Path(t);s=self.fixture(root,{'agentName':'lead'})
                (s/member).rename(root/'outside');(s/member).symlink_to(root/'outside',target_is_directory=True)
                with self.assertRaises(ValueError):_find_expert_body(s)
                self.assertTrue(inspect_package(s,capability_type='expert')['inventory_issues'])

    def test_malformed_metadata_and_conflicting_plugins_rejected(self):
        with tempfile.TemporaryDirectory() as t:
            s=self.fixture(Path(t),{'agentName':'lead'})
            (s/'plugin.json').write_text(json.dumps({'agentName':'architect'}))
            with self.assertRaises(ValueError):_find_expert_body(s)
            (s/'plugin.json').write_text('{')
            with self.assertRaises(ValueError):_find_expert_body(s)

if __name__=='__main__':unittest.main()
