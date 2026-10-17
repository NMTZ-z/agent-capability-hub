from pathlib import Path
import tempfile,unittest
from ach.package_review import inspect_package

class PackageRoleTests(unittest.TestCase):
 def test_raw_expert_uses_its_real_entry_without_missing_skill_diagnostic(self):
  with tempfile.TemporaryDirectory() as tmp:
   root=Path(tmp);(root/"agents").mkdir()
   (root/"agents/expert.md").write_text("# Meeting notes\nSummarize supplied decisions and owners.\n")
   packet=inspect_package(root,capability_type="expert")
   self.assertEqual(packet["entry_file"],"agents/expert.md")
   self.assertEqual(packet["inventory_issues"],[])
   self.assertIsNotNone(packet["asset_digest"])

 def test_expert_avatar_is_preserved_while_only_reviewed_text_core_is_admitted(self):
  import hashlib,struct,zlib
  from ach.reviewed_library import ReviewedLibrary
  from tests.test_reviewed_library import clean_review
  def chunk(kind,data):
   return struct.pack(">I",len(data))+kind+data+struct.pack(">I",zlib.crc32(kind+data)&0xffffffff)
  image=b"\x89PNG\r\n\x1a\n"+chunk(b"IHDR",struct.pack(">IIBBBBB",1,1,8,2,0,0,0))+chunk(b"IDAT",zlib.compress(b"\0\0\0\0"))+chunk(b"IEND",b"")
  with tempfile.TemporaryDirectory() as tmp:
   root=Path(tmp);source=root/"expert";(source/"agents").mkdir(parents=True);(source/"avatars").mkdir()
   (source/"agents/expert.md").write_text("# Team notes\nSummarize supplied decisions and owners.\n")
   (source/"plugin.json").write_text('{"avatar":"avatars/expert.png","purpose":"display"}\n')
   (source/"avatars/expert.png").write_bytes(image)
   service=ReviewedLibrary(root/"home");staged=service.prepare(source,"expert")
   self.assertEqual(staged["status"],"needs_review")
   request=service.request(staged["import_id"])
   attachment=next(f for f in request["files"] if f["path"]=="source/avatars/expert.png")
   self.assertEqual(attachment["role_candidate"],"display_attachment")
   record=clean_review(request);record["reviewed_files"]={f["path"]:f["sha256"] for f in request["files"] if f["text"] is not None}
   record["reviewer"]["kind"]="agent_content_role_review"
   record["attachment_assessments"]=[{"path":attachment["path"],"sha256":attachment["sha256"],"role":"display_only","state":"preserved_not_used","reason":"Plugin declares a display avatar; supplied-text notes workflow does not use image content."}]
   result=service.submit(staged["import_id"],record)
   self.assertEqual(result["status"],"admitted")
   self.assertEqual(result["coverage"]["files_reviewed"],3)
   self.assertEqual(result["coverage"]["unreviewed_display_attachments"],[attachment["path"]])
   read=ReviewedLibrary(root/"home").read("expert","expert")
   saved=next(f for f in read["files"] if f["path"]==attachment["path"])
   self.assertEqual(Path(saved["local_path"]).read_bytes(),image)
   self.assertEqual(saved["sha256"],hashlib.sha256(image).hexdigest())
   self.assertEqual(read["review"]["review_scope"],"textual_core_with_preserved_display_attachments")
   self.assertFalse(read["execution_authorized"])
   record["attachment_assessments"][0]["role"]="core_reference"
   missing=service.submit(staged["import_id"],record)
   self.assertEqual(missing["content_verdict"],"incomplete")
   with self.assertRaisesRegex(ValueError,"unavailable"):
    service.read("expert","expert")

 def test_capacity_or_specialized_attachment_is_processing_work_not_security_rejection(self):
  from ach.reviewed_library import ReviewedLibrary
  with tempfile.TemporaryDirectory() as tmp:
   root=Path(tmp);service=ReviewedLibrary(root/"home")
   for name,filename,data,category in [
    ("large","SKILL.md",b"x"*2_000_001,"capacity"),
    ("binary","data.bin",b"\x00\xff","specialized_attachment_review")]:
    source=root/name;source.mkdir();(source/"SKILL.md").write_text("# Notes\nSummarize the supplied notes.\n")
    (source/filename).write_bytes(data)
    result=service.prepare(source,"skill")
    self.assertEqual(result["status"],"processing_pending")
    self.assertEqual(result["security_assessment"],"not_assessed")
    self.assertIn(category,{r["category"] for r in result["processing_requirements"]})
    self.assertFalse(result["formal_library_entry"])
    self.assertIsNone(result.get("import_id"))
