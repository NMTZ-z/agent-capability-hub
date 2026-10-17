from pathlib import Path
import sys,tempfile,unittest
from unittest.mock import patch
from ach.server.mcp_server import create_server
from tests.test_mcp_server import fake_mcp_modules
from tests.test_reviewed_library import clean_review

class AgentAdmissionMcpTests(unittest.TestCase):
 def server(self,root):
  with patch.dict(sys.modules,dict(zip(("mcp","mcp.server","mcp.server.fastmcp"),fake_mcp_modules()))):
   return create_server(root)
 def test_mcp_review_admission_then_new_session_existing_search_and_typed_read(self):
  with tempfile.TemporaryDirectory() as temp:
   t=Path(temp);root=t/"home";source=t/"new-skill";source.mkdir()
   (source/"SKILL.md").write_text("# Editing\nKeep all original numbers.\n")
   server=self.server(root)
   staged=server.tools["prepare_package_import"](str(source),"skill")
   request=server.tools["get_package_review_request"](staged["import_id"])
   record=clean_review(request)
   admitted=server.tools["submit_package_review"](staged["import_id"],record)
   self.assertEqual(admitted["status"],"admitted")
   restarted=self.server(root)
   results=restarted.tools["search_capabilities"]("numbers",types=["skill"])
   self.assertEqual(results[0]["id"],"new-skill")
   read=restarted.tools["inspect_skill"]("new-skill")
   self.assertEqual(read["body"],(source/"SKILL.md").read_text())
   self.assertEqual(len(read["files"]),2)
   self.assertFalse(read["execution_authorized"])
   self.assertEqual(restarted.tools["read_reviewed_capability"]("new-skill","skill")["body"],read["body"])
 def test_expert_and_batch_share_review_submission_and_expose_contract(self):
  with tempfile.TemporaryDirectory() as temp:
   t=Path(temp);root=t/"home";archive=t/"snapshot";(archive/"experts/notes").mkdir(parents=True)
   (archive/"experts/notes/PLAYBOOK.md").write_text("# Notes\nSummarize meeting decisions and owners.\n")
   server=self.server(root)
   rows=server.tools["prepare_workbuddy_library"](str(archive))["items"]
   request=server.tools["get_package_review_request"](rows[0]["import_id"])
   result=server.tools["submit_package_reviews"]([{"import_id":rows[0]["import_id"],"record":clean_review(request)}])
   self.assertEqual(result[0]["status"],"admitted")
   restarted=self.server(root)
   self.assertIn("meeting decisions",restarted.tools["get_expert_playbook"]("notes")["body"])
   contract=restarted.tools["get_package_import_contract"]()
   self.assertEqual(contract["semantic_reviewer"],"caller_host_agent")
   self.assertFalse(contract["installs_or_executes_source"])
   self.assertTrue(contract["persists_to_local_library"])
   self.assertEqual(contract["host_observations"]["key"],"condition.id")
   self.assertEqual(contract["review_record_field_types"]["execution_conditions.requires"],"nonempty string")
