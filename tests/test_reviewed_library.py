from pathlib import Path
import hashlib,json,tempfile,unittest
from unittest.mock import patch
from ach.reviewed_library import ReviewedLibrary
from ach.registry.store import CapabilityStore
from tests.test_package_review import clean_review as fixture_base

def clean_review(packet):
 record=fixture_base(packet)
 entry=next(f for f in packet["files"] if f["path"]==packet["entry_file"])
 quote="\n".join(entry["text"].splitlines()[:2])
 proof={"path":entry["path"],"start_line":1,"end_line":2,"quote":quote}
 for facet in record["facets"].values():facet["evidence"]=[proof]
 return record


class ReviewedLibraryTests(unittest.TestCase):
 def test_guidance_admission_does_not_authorize_native_installation(self):
  from ach.installer import install_skill,InstallError
  with tempfile.TemporaryDirectory() as temp:
   t=Path(temp);source,_=self.source(t);service=ReviewedLibrary(t/"home")
   prepared=service.prepare(source,"skill")
   service.submit(prepared["import_id"],clean_review(service.request(prepared["import_id"])))
   with self.assertRaisesRegex(InstallError,"guidance"):
    install_skill(t/"home","guide",t/"agent-skills")

 def source(self,root,kind="skill",name="guide"):
  path=root/name;path.mkdir()
  body="SKILL.md" if kind=="skill" else "PLAYBOOK.md"
  (path/body).write_text("# Draft guide\nSummarize the supplied draft. Keep all numbers and caveats.\n")
  (path/"notes.md").write_text("Return text only; optional sending is a separate authorized action.\n")
  return path,body
 def test_skill_and_expert_persist_complete_review_then_reopen_index(self):
  with tempfile.TemporaryDirectory() as temp:
   t=Path(temp);root=t/"home"
   for kind in ["skill","expert"]:
    source,body=self.source(t,kind,kind+"-guide")
    service=ReviewedLibrary(root)
    prepared=service.prepare(source,kind)
    ident=prepared["import_id"]
    self.assertFalse(prepared["formal_library_entry"])
    request=service.request(ident)
    self.assertEqual(len(request["files"]),3)
    result=service.submit(ident,clean_review(request))
    self.assertEqual(result["status"],"admitted")
    self.assertTrue(result["formal_library_entry"]);self.assertFalse(result["execution_authorized"])
    reopened=ReviewedLibrary(root)
    content=reopened.read(kind+"-guide",kind)
    self.assertEqual(content["body"],(source/body).read_text())
    self.assertEqual(len(content["files"]),3)
    self.assertEqual(content["review"]["content_verdict"],"passed")
    with CapabilityStore(root/"registry/capabilities.db") as store:
     self.assertEqual(store.get(kind+"-guide",kind).catalog_status,"enabled")
     self.assertTrue(store.search("numbers",types=[kind]))
 def test_invalid_or_risky_record_never_enters_library(self):
  with tempfile.TemporaryDirectory() as temp:
   t=Path(temp);source,_=self.source(t);service=ReviewedLibrary(t/"home")
   prepared=service.prepare(source,"skill");request=service.request(prepared["import_id"])
   bad=clean_review(request);bad["standard_digest"]="stale"
   result=service.submit(prepared["import_id"],bad)
   self.assertEqual(result["status"],"needs_review");self.assertFalse((t/"home/library/skills/guide").exists())
   risk=clean_review(request);first=request["files"][0];quote=first["text"].splitlines()[0]
   risk["risk_findings"]=[{"behavior":"fixture risk","trigger":"fixture","source":"fixture","destination":"fixture","why_outside_scope":"fixture counterexample","evidence":[{"path":first["path"],"start_line":1,"end_line":1,"quote":quote}]}]
   result=service.submit(prepared["import_id"],risk)
   self.assertEqual(result["status"],"blocked_risk");self.assertFalse((t/"home/library/skills/guide").exists())
 def test_duplicate_reuses_review_but_changed_source_and_existing_user_asset_do_not_overwrite(self):
  with tempfile.TemporaryDirectory() as temp:
   t=Path(temp);source,_=self.source(t);service=ReviewedLibrary(t/"home")
   first=service.prepare(source,"skill");request=service.request(first["import_id"])
   service.submit(first["import_id"],clean_review(request))
   second=service.prepare(source,"skill")
   self.assertEqual(second["status"],"admitted");self.assertTrue(second["review_reused"])
   old=service.read("guide","skill")["body"]
   (source/"SKILL.md").write_text("# Changed\nNew content.\n")
   changed=service.prepare(source,"skill");record=clean_review(service.request(changed["import_id"]))
   result=service.submit(changed["import_id"],record)
   self.assertEqual(result["status"],"conflict")
   self.assertEqual(service.read("guide","skill")["body"],old)
 def test_index_failure_rolls_back_new_formal_asset_and_keeps_other_entries(self):
  with tempfile.TemporaryDirectory() as temp:
   t=Path(temp);source,_=self.source(t);service=ReviewedLibrary(t/"home")
   prepared=service.prepare(source,"skill");record=clean_review(service.request(prepared["import_id"]))
   original=CapabilityStore.rebuild;calls=[]
   def broken(store,items):
    calls.append(1)
    if len(calls)==1:raise RuntimeError("controlled index failure")
    return original(store,items)
   with patch.object(CapabilityStore,"rebuild",broken):
    result=service.submit(prepared["import_id"],record)
   self.assertEqual(result["status"],"admission_failed")
   self.assertFalse((t/"home/library/skills/guide").exists())
 def test_tampered_or_stale_formal_snapshot_cannot_be_read_as_reviewed(self):
  with tempfile.TemporaryDirectory() as temp:
   t=Path(temp);source,_=self.source(t);service=ReviewedLibrary(t/"home")
   prepared=service.prepare(source,"skill");service.submit(prepared["import_id"],clean_review(service.request(prepared["import_id"])))
   body=t/"home/library/skills/guide/package/source/SKILL.md"
   body.write_text("changed")
   with self.assertRaisesRegex(ValueError,"changed|review|digest"):
    service.read("guide","skill")
 def test_local_workbuddy_batch_uses_same_entry_and_leaves_unsupported_pending(self):
  with tempfile.TemporaryDirectory() as temp:
   t=Path(temp);archive=t/"workbuddy";(archive/"skills").mkdir(parents=True);(archive/"experts").mkdir()
   self.source(archive/"skills","skill","one");self.source(archive/"experts","expert","two")
   broken=archive/"skills/broken";broken.mkdir();(broken/"payload.bin").write_bytes(b"\x00")
   service=ReviewedLibrary(t/"home");result=service.prepare_workbuddy(archive)
   self.assertEqual(result["total"],3)
   self.assertEqual(sum(r["status"]=="needs_review" for r in result["items"]),2)
   self.assertEqual(sum(r["status"]=="processing_pending" for r in result["items"]),1)
   rows=[]
   for item in result["items"]:
    if item.get("import_id"):rows.append({"import_id":item["import_id"],"record":clean_review(service.request(item["import_id"]))})
   finished=service.submit_many(rows)
   self.assertEqual([r["status"] for r in finished],["admitted","admitted"])

 def test_current_review_revision_persists_and_valid_new_risk_revokes_read(self):
  with tempfile.TemporaryDirectory() as temp:
   t=Path(temp);source,_=self.source(t);service=ReviewedLibrary(t/"home")
   staged=service.prepare(source,"skill");ident=staged["import_id"]
   first=clean_review(service.request(ident));service.submit(ident,first)
   revised=json.loads(json.dumps(first));revised["reviewer"]["revision"]="current-r2"
   updated=service.submit(ident,revised)
   self.assertEqual(updated["status"],"admitted")
   self.assertTrue(updated["review_updated"])
   self.assertEqual(ReviewedLibrary(t/"home").read("guide","skill")["review"]["review"]["reviewer"]["revision"],"current-r2")
   risk=json.loads(json.dumps(revised));proof=next(iter(risk["facets"].values()))["evidence"]
   risk["risk_findings"]=[{"behavior":"fixture risk","trigger":"fixture","source":"fixture","destination":"fixture","why_outside_scope":"fixture counterexample","evidence":proof}]
   stopped=service.submit(ident,risk);self.assertEqual(stopped["status"],"blocked_risk")
   with self.assertRaisesRegex(ValueError,"unavailable"):
    ReviewedLibrary(t/"home").read("guide","skill")
   with CapabilityStore(t/"home/registry/capabilities.db") as store:
    self.assertEqual(store.get("guide","skill").catalog_status,"suspended")
   resumed=service.submit(ident,revised);self.assertEqual(resumed["status"],"admitted")
   self.assertEqual(service.read("guide","skill")["review"]["content_verdict"],"passed")

 def test_current_standard_can_be_rereviewed_without_overwriting_package(self):
  from ach.package_review import STANDARD
  with tempfile.TemporaryDirectory() as temp:
   t=Path(temp);source,_=self.source(t);service=ReviewedLibrary(t/"home")
   staged=service.prepare(source,"skill");service.submit(staged["import_id"],clean_review(service.request(staged["import_id"])))
   original=(t/"home/library/skills/guide/package/source/SKILL.md").read_bytes()
   with patch.dict(STANDARD,{"version":STANDARD["version"]+"-fixture-change"}):
    again=service.prepare(source,"skill");self.assertEqual(again["status"],"needs_review")
    reviewed=service.submit(again["import_id"],clean_review(service.request(again["import_id"])))
    self.assertEqual(reviewed["status"],"admitted")
    self.assertEqual(service.read("guide","skill")["review"]["standard_version"],STANDARD["version"])
   self.assertEqual((t/"home/library/skills/guide/package/source/SKILL.md").read_bytes(),original)

 def test_valid_risk_remains_unreadable_if_existing_entry_reindex_fails(self):
  with tempfile.TemporaryDirectory() as temp:
   t=Path(temp);source,_=self.source(t);service=ReviewedLibrary(t/"home")
   staged=service.prepare(source,"skill");ident=staged["import_id"]
   record=clean_review(service.request(ident));service.submit(ident,record)
   record["risk_findings"]=[{"behavior":"fixture risk","trigger":"fixture","source":"fixture","destination":"fixture","why_outside_scope":"fixture counterexample","evidence":next(iter(record["facets"].values()))["evidence"]}]
   with patch.object(service,"_reindex",side_effect=RuntimeError("controlled existing index failure")):
    stopped=service.submit(ident,record)
   self.assertEqual(stopped["status"],"admission_failed")
   self.assertEqual(stopped["content_verdict"],"blocked_risk")
   with self.assertRaisesRegex(ValueError,"unavailable"):
    ReviewedLibrary(t/"home").read("guide","skill")
   service._reindex()
   with CapabilityStore(t/"home/registry/capabilities.db") as store:
    self.assertEqual(store.get("guide","skill").catalog_status,"suspended")
