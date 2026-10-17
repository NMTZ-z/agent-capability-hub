from pathlib import Path
import hashlib,tempfile,unittest
from ach.recommended import RecommendedStart
from ach.reviewed_library import ReviewedLibrary
from tests.test_reviewed_library import clean_review

class RecommendedStartTests(unittest.TestCase):
 def test_profile_queue_advances_after_review_and_reuses_records_without_human_file_transfer(self):
  with tempfile.TemporaryDirectory() as tmp:
   t=Path(tmp);source=t/"snapshot/experts/notes";source.mkdir(parents=True)
   body=b"# Team notes\nSummarize supplied decisions and owners.\n";(source/"PLAYBOOK.md").write_bytes(body)
   profile={"id":"everyday-test","source":{"repository":"https://example.invalid/archive","commit":"a"*40},"packages":[{"path":"experts/notes","type":"expert","id":"notes","task_reason":"Turn meeting notes into decisions and owners.","files":{"PLAYBOOK.md":hashlib.sha256(body).hexdigest()}}]}
   flow=RecommendedStart(t/"home",profile=profile)
   initial=flow.prepare(t/"snapshot")
   self.assertEqual(initial["counts"]["needs_review"],1)
   queue=flow.queue(initial["run_id"])
   self.assertEqual(len(queue["next"]),1)
   item=queue["next"][0];service=ReviewedLibrary(t/"home")
   request=service.request(item["import_id"])
   self.assertEqual(service.submit(item["import_id"],clean_review(request))["status"],"admitted")
   current=RecommendedStart(t/"home",profile=profile).queue(initial["run_id"])
   self.assertEqual(current["next"],[]);self.assertEqual(current["counts"]["admitted"],1)
   self.assertEqual(current["items"][0]["content_verdict"],"passed")
   self.assertTrue(current["items"][0]["readable"])
   self.assertEqual(current["items"][0]["issues"],[])
   self.assertTrue(current["items"][0]["review_reused"])
   repeated=flow.prepare(t/"snapshot")
   self.assertEqual(repeated["counts"]["admitted"],1)
   self.assertTrue(repeated["items"][0]["review_reused"])
   self.assertFalse(repeated["preapproved"])

   (source/"PLAYBOOK.md").write_text("# Changed\nDifferent instructions.\n")
   changed=flow.prepare(t/"snapshot")
   self.assertEqual(changed["counts"]["needs_source"],1)
   self.assertEqual(changed["next"],[])
   self.assertEqual(service.read("notes","expert")["body"],body.decode())

 def test_public_mcp_exposes_profile_and_missing_source_is_not_approved(self):
  import sys
  from unittest.mock import patch
  from ach.server.mcp_server import create_server
  from tests.test_mcp_server import fake_mcp_modules
  with tempfile.TemporaryDirectory() as tmp:
   with patch.dict(sys.modules,dict(zip(("mcp","mcp.server","mcp.server.fastmcp"),fake_mcp_modules()))):
    server=create_server(Path(tmp)/"home")
   profile=server.tools["get_recommended_profile"]()
   self.assertTrue(profile["selection_is_not_approval"])
   result=server.tools["prepare_recommended_library"](str(Path(tmp)/"missing-snapshot"))
   self.assertEqual(result["counts"]["needs_source"],len(profile["packages"]))
   self.assertEqual(server.tools["get_recommended_review_queue"](result["run_id"])["next"],[])
