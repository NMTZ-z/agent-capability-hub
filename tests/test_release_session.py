"""C2 product paths using original local sources and host-submitted synthetic choices."""
import asyncio
import copy
from dataclasses import asdict
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

from ach.maintainer_library import HostDecision, MaintainerLibrary
from ach.maintainer_results import digest
from ach.release_session import ReleaseSession
from tests.test_maintainer_library import synthetic, simulated_host


class Host:
    def __init__(self, action="accept", support=True):
        self.client_capabilities = {"elicitation": {"form": {}}} if support else {}
        self.action = action
        self.calls = []
        self.reply = None
        self.change = None

    async def elicit_form(self, *, message, requested_schema):
        self.calls.append((message, requested_schema))
        if self.change:
            self.change()
        if self.reply is not None:
            return self.reply
        properties = requested_schema["properties"]
        if "oneOf" in properties["confirm"]:
            return {"action": self.action, "content": {"confirm": properties["confirm"]["oneOf"][1]["const"]}}
        return {"action": self.action, "content": {"confirm": True,
                "choice_binding": properties["choice_binding"]["default"]}}


class ReleaseSessionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve(); self.root = self.base / "data"
        self.repo = self.base / "source"; self.manifest = synthetic(self.repo, 12)
        self.path = self.base / "release.json"; self.path.write_text(json.dumps(self.manifest))
        self.key = digest(self.manifest); self.product = ReleaseSession(self.root, [self.path]); self.host = Host()

    def preview(self, **kwargs):
        return self.product.preview(self.host, self.key, **kwargs)

    def confirm(self, preview):
        return asyncio.run(self.product.confirm(self.host, preview["preview_id"]))

    def enabled(self):
        self.assertEqual(self.confirm(self.preview())["status"], "choice_recorded")
        self.assertEqual(self.product.library.resume(self.key, local_repository=str(self.repo))["admitted"], 12)

    def test_discovery_paging_and_preview_are_read_only_and_not_ten_capacity(self):
        releases = self.product.list_releases()["releases"]
        self.assertEqual(releases[0]["total"],12)
        first = self.product.items(self.key,0,7); second = self.product.items(self.key,7,7)
        self.assertEqual((len(first["items"]),first["next_offset"],len(second["items"]),second["next_offset"]),(7,7,5,None))
        self.assertFalse(first["loads_source_packages"])
        for scope,count in [("all",12),("skills",6),("experts",6)]:
            self.assertEqual(self.preview(scope=scope)["selected_count"],count)
        self.assertFalse(self.root.exists())

    def test_selected_scope_is_server_bound_and_rejects_ambiguous_arguments(self):
        selected=["skills/sample-00","experts/sample-01"]
        p=self.preview(scope="selected",selected_ids=selected)
        p["selected_ids"].append("skills/sample-02")  # Returned object is not the stored choice.
        result=self.confirm(p)
        self.assertEqual(result["outcome"]["status"]["selected_total"],2)
        with self.assertRaises(ValueError):self.preview(scope="all",selected_ids=selected)
        with self.assertRaises(ValueError):self.preview(scope="selected",selected_ids=[])

    def test_accept_persists_host_submitted_provenance_not_human_authentication(self):
        result=self.confirm(self.preview())
        self.assertFalse(result["human_identity_verified"])
        self.assertEqual(result["choice_provenance"],"host_submitted_via_session_elicitation")
        trust=json.loads((self.product.library._job(self.key)/"trust.json").read_text())
        self.assertEqual(trust["events"][0]["confirmation_source"],"mcp_elicitation_host_submitted")
        self.assertFalse((self.root/".maintainer-library/entries").exists())
        display=json.loads(self.host.calls[0][0].split('\n',1)[1])
        self.assertEqual(display["manifest_digest"],self.key)
        self.assertEqual(len(display["selected_ids"]),12)
        self.assertEqual(display["source"],self.manifest["source"])

    def test_decline_cancel_and_false_answer_have_no_durable_effect(self):
        for action in ["decline","cancel"]:
            with self.subTest(action=action):
                self.host.action=action
                self.assertFalse(self.confirm(self.preview())["changed"])
                self.assertFalse(self.root.exists())
        self.host.action="accept"
        async def false_reply(**kwargs):
            return {"action":"accept","content":{"confirm":False,"choice_binding":kwargs["requested_schema"]["properties"]["choice_binding"]["default"]}}
        self.host.elicit_form=false_reply
        self.assertEqual(self.confirm(self.preview())["status"],"confirmation_declined")
        self.assertFalse(self.root.exists())

    def test_unknown_url_only_and_missing_support_do_not_fallback(self):
        for caps in [None,{}, {"elicitation":{"url":{}}}]:
            with self.subTest(caps=caps):
                self.host.client_capabilities=caps
                value=self.confirm(self.preview())
                self.assertEqual(value["status"],"confirmation_unavailable")
                self.assertIn("next_step",value["host"])
        self.assertEqual(self.host.calls,[]);self.assertFalse(self.root.exists())

    def test_legacy_empty_elicitation_declares_form_support(self):
        self.host.client_capabilities = {"elicitation": {}}
        preview = self.preview()
        self.assertTrue(preview["host"]["form_elicitation_declared"])
        self.assertEqual(self.confirm(preview)["status"], "choice_recorded")
        self.assertEqual(len(self.host.calls), 1)

    def test_timeout_consumes_preview_and_late_reply_cannot_be_reused(self):
        async def slow(**kwargs):await asyncio.sleep(.05)
        self.host.elicit_form=slow;self.product.confirmation_timeout=.001
        p=self.preview()
        self.assertEqual(self.confirm(p)["status"],"confirmation_timeout")
        with self.assertRaisesRegex(ValueError,"consumed"):self.confirm(p)
        self.assertFalse(self.root.exists())
        async def late_after_cancel(**kwargs):
            try:
                await asyncio.sleep(.05)
            except asyncio.CancelledError:
                pass
            return {"action":"accept", "content":{"confirm":True,
                "choice_binding":kwargs["requested_schema"]["properties"]["choice_binding"]["default"]}}
        self.host.elicit_form=late_after_cancel
        self.assertEqual(self.confirm(self.preview())["status"],"confirmation_timeout")
        self.assertFalse(self.root.exists())

    def test_transport_unavailable_is_honest_and_no_consent_fallback(self):
        async def missing(**kwargs):raise RuntimeError("synthetic missing backchannel")
        self.host.elicit_form=missing
        self.assertEqual(self.confirm(self.preview())["status"],"confirmation_unavailable")
        self.assertFalse(self.root.exists())

    def test_preview_expiry_and_cross_session_use_are_rejected(self):
        p=self.preview()
        with self.assertRaisesRegex(ValueError,"another session"):
            asyncio.run(self.product.confirm(Host(),p["preview_id"]))
        with patch('ach.release_session.time.monotonic',return_value=self.product.previews[p["preview_id"]]["created"]+601):
            self.assertEqual(self.confirm(p)["status"],"preview_expired")
        self.assertFalse(self.root.exists())

    def test_changed_digest_before_or_during_confirmation_does_not_persist(self):
        original=self.path.read_text()
        for during in [False,True]:
            with self.subTest(during=during):
                p=self.preview()
                changed=copy.deepcopy(self.manifest);changed["statement"]="Changed publisher statement"
                change=lambda:self.path.write_text(json.dumps(changed))
                if during:self.host.change=change
                else:change()
                with self.assertRaisesRegex(ValueError,"changed"):self.confirm(p)
                self.assertFalse(self.root.exists())
                self.path.write_text(original);self.host.change=None

    def test_old_response_and_wrong_bound_selection_are_rejected(self):
        self.confirm(self.preview())
        old={"action":"accept","content":{"confirm":True,"choice_binding":self.host.calls[0][1]["properties"]["choice_binding"]["default"]}}
        revision=self.product.library.trust_revision(self.key)
        self.host.reply=old
        value=self.confirm(self.preview(scope="skills"))
        self.assertEqual(value["status"],"confirmation_binding_mismatch")
        self.assertEqual(self.product.library.trust_revision(self.key),revision)
        self.host.reply={"action":"accept","content":{"accepted":True}}
        self.assertEqual(self.confirm(self.preview())["status"],"confirmation_binding_mismatch")

    def test_trust_revision_change_and_atomic_commit_guard_prevent_stale_accept(self):
        p=self.preview()
        other=MaintainerLibrary(self.root,consent_handler=lambda _:HostDecision(False,"other-choice"))
        self.host.change=lambda:other.choose(self.manifest,expected_digest=self.key,selected_ids=["skills/sample-00"])
        with self.assertRaisesRegex(ValueError,"trust changed"):self.confirm(p)
        revision=self.product.library.trust_revision(self.key)
        accepted=MaintainerLibrary(self.root,consent_handler=simulated_host)
        with self.assertRaisesRegex(ValueError,"stale confirmation"):
            accepted.choose(self.manifest,expected_digest=self.key,selected_ids=["skills/sample-00"],expected_trust_revision=None)
        self.assertEqual(self.product.library.trust_revision(self.key),revision)

    def test_withdrawal_uses_same_host_path_and_removes_search_and_plans(self):
        from ach.planning import resolve_task_response
        self.enabled()
        before=resolve_task_response(self.root,"Summarize supplied text",agent="example-assistant")
        self.assertTrue(before["selected"])
        self.assertTrue(all(i["usage_mode"]=="mcp_guidance" and not i["execution_authorized"] for i in before["selected"]))
        self.assertEqual(self.confirm(self.preview(operation="withdraw"))["status"],"choice_recorded")
        self.assertEqual(resolve_task_response(self.root,"Summarize supplied text")["selected"],[])
        self.assertEqual(self.product.library.search("Summarize"),[])
        self.assertEqual(len(list((self.root/".maintainer-library/entries").glob('*/*/entry.json'))),12)

    def test_declining_withdrawal_keeps_existing_reads(self):
        self.enabled();self.host.action="decline"
        self.assertEqual(self.confirm(self.preview(operation="withdraw"))["status"],"confirmation_decline")
        self.assertIn("Summarize",self.product.library.read("sample-00","skill")["body"])

    def test_search_filters_and_changed_package_exclusion_are_actual(self):
        from ach.planning import resolve_task_response
        self.enabled();service=self.product.library
        self.assertEqual(len(service.search("",types=["skill"],statuses=["enabled"],readiness=["unknown"],limit=100)),6)
        self.assertEqual(service.search("",readiness=["ready"]),[])
        self.assertEqual(service.search("",domains=["invented-domain"]),[])
        (service._entry("skills/sample-00")/"complete/GUIDE.md").write_text("changed")
        self.assertEqual(len(service.search("",limit=100)),11)
        plan=resolve_task_response(self.root,"sample-00 Summarize supplied text")
        self.assertFalse(any(x["id"]=="sample-00" for x in plan["selected"]))

    def test_serialized_metadata_flags_cannot_forge_verified_resolver_type(self):
        from ach.registry.models import Capability
        from ach.resolver import resolve_task
        self.enabled();real=self.product.library.capabilities()[0]
        forged=Capability(**asdict(real))
        self.assertTrue(resolve_task("Summarize supplied text",[real]).selected)
        self.assertEqual(resolve_task("Summarize supplied text",[forged]).selected,())

    def test_default_server_discovery_and_native_install_explain_mcp_availability(self):
        from ach.server.mcp_server import create_server
        from tests.test_mcp_server import fake_mcp_modules
        self.enabled()
        with patch.dict(sys.modules,dict(zip(("mcp","mcp.server","mcp.server.fastmcp"),fake_mcp_modules()))):
            server=create_server(self.root,maintainer_release_paths=[self.path],codex_home=self.base/'unused-home')
        tools=server.tools
        self.assertEqual(len(tools['list_maintainer_releases']()['releases']),1)
        ctx=types.SimpleNamespace(session=self.host)
        p=tools['preview_maintainer_release'](self.key,scope='skills',ctx=ctx)
        self.assertEqual(asyncio.run(tools['confirm_maintainer_release'](p['preview_id'],ctx=ctx))['status'],'choice_recorded')
        self.assertEqual(tools['install_skill']('sample-00','codex',confirm=True)['status'],'mcp_available_native_install_unsupported')
        self.assertFalse((self.base/'unused-home').exists())
        self.assertEqual(len(tools['search_capabilities']('',statuses=['enabled'],readiness=['unknown'],limit=100)['items']),6)

    def test_no_configured_release_or_symlink_does_not_silently_load_other_files(self):
        self.assertEqual(ReleaseSession(self.root).list_releases()['releases'][0]['total'],724)
        link=self.base/'link.json';link.symlink_to(self.path)
        with self.assertRaises(ValueError):ReleaseSession(self.root,[link])
        with self.assertRaises(ValueError):self.product.items('a'*64)

    def test_request_scoped_sdk_wrappers_bind_to_server_connection_not_client_labels(self):
        connection=object()
        first=Host();first._connection=connection
        second=Host();second._connection=connection
        preview=self.product.preview(first,self.key)
        foreign=Host();foreign._connection=object()
        foreign.client_params=second.client_params={"clientInfo":{"name":"same-spoofed-label"}}
        with self.assertRaisesRegex(ValueError,"another session"):
            asyncio.run(self.product.confirm(foreign,preview["preview_id"]))
        self.assertEqual(asyncio.run(self.product.confirm(second,preview["preview_id"]))["status"],"choice_recorded")
        # Unknown wrappers with a null or primitive connection marker must not
        # accidentally share an identity merely because their labels match.
        for marker in [None, "shared-client-label"]:
            one=Host();two=Host();one._connection=two._connection=marker
            another=self.product.preview(one,self.key)
            with self.assertRaisesRegex(ValueError,"another session"):
                asyncio.run(self.product.confirm(two,another["preview_id"]))
