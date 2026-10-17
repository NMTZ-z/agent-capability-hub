from pathlib import Path
import base64,hashlib,io,json,tempfile,unittest
from unittest.mock import patch
from urllib.error import HTTPError
from ach.github_package import fetch_github_package

COMMIT="a"*40
URL=f"https://github.com/demo/repo/tree/{COMMIT}/skills/demo"
def blob(raw):return hashlib.sha1(b"blob "+str(len(raw)).encode()+b"\0"+raw).hexdigest()
class GitHubPackageTests(unittest.TestCase):
 def test_expert_display_avatar_fetch_preserves_complete_original_bytes_without_approval(self):
  import struct,zlib
  def chunk(kind,raw):
   return struct.pack(">I",len(raw))+kind+raw+struct.pack(">I",zlib.crc32(kind+raw)&0xffffffff)
  image=b"\x89PNG\r\n\x1a\n"+chunk(b"IHDR",struct.pack(">IIBBBBB",1,1,8,2,0,0,0))+chunk(b"IDAT",zlib.compress(b"\0\0\0\0"))+chunk(b"IEND",b"")
  ident=blob(image)
  data,calls,get=self.transport(extra={"path":"avatars/demo.png","type":"blob","mode":"100644","sha":ident,"size":len(image)})
  data["/git/trees/"+"d"*40+"?recursive=1"]["tree"][0]["path"]="PLAYBOOK.md"
  data[f"/git/blobs/{ident}"]={"sha":ident,"size":len(image),"encoding":"base64","content":base64.b64encode(image).decode()}
  with tempfile.TemporaryDirectory() as temp,patch("ach.github_package._json_get",side_effect=get):
   dest=Path(temp)/"bundle";result=fetch_github_package(URL,dest,capability_type="expert")
   self.assertEqual(result["status"],"fetched");self.assertFalse(result["readable"])
   self.assertEqual((dest/"package/avatars/demo.png").read_bytes(),image)
   provenance=json.loads((dest/"provenance.json").read_text())
   self.assertEqual(len(provenance["files"]),2)
   avatar=next(row for row in provenance["files"] if row["path"]=="avatars/demo.png")
   self.assertEqual(avatar["sha256"],hashlib.sha256(image).hexdigest())

 def test_expert_playbook_fetch_is_supported_only_when_explicitly_requested(self):
  data,calls,get=self.transport()
  data["/git/trees/"+"d"*40+"?recursive=1"]["tree"][0]["path"]="PLAYBOOK.md"
  for kind,expected in [("expert","fetched"),("skill","unsupported")]:
   with self.subTest(kind=kind),tempfile.TemporaryDirectory() as temp,patch("ach.github_package._json_get",side_effect=get):
    result=fetch_github_package(URL,Path(temp)/"bundle",capability_type=kind)
    self.assertEqual(result["status"],expected)

 def test_public_cli_fetch_and_request_file_are_generic_and_do_not_approve(self):
  import contextlib
  from ach.cli import main
  data,calls,get=self.transport()
  with tempfile.TemporaryDirectory() as temp,patch("ach.github_package._json_get",side_effect=get):
   root=Path(temp);state=root/"state";bundle=root/"bundle";receipt=root/"fetch.json"
   def call(*args):
    stream=io.StringIO()
    with contextlib.redirect_stdout(stream): code=main(["--root",str(state),*map(str,args)])
    return code,json.loads(stream.getvalue())
   code,result=call("fetch-github-package",URL,"--destination",bundle,"--output",receipt)
   self.assertEqual(code,0);self.assertEqual(json.loads(receipt.read_text()),result)
   code,rows=call("import-package",bundle/"package")
   self.assertEqual(rows[0]["content_verdict"],"needs_review")
   request_path=root/"request.json"
   code,request=call("review-request",rows[0]["package_id"],"--output",request_path)
   self.assertEqual(code,0);self.assertEqual(json.loads(request_path.read_text()),request)
   self.assertEqual(request["response_contract"]["format"],"single_review_record")
   self.assertIn("risk_findings",request["response_contract"]["required_fields"])
   code,denied=call("read-package",rows[0]["package_id"])
   self.assertEqual(code,1);self.assertNotIn("guidance",denied)
 def test_cli_unsupported_url_has_explicit_nonzero_status_and_recorded_output(self):
  import contextlib
  from ach.cli import main
  with tempfile.TemporaryDirectory() as temp,patch("ach.github_package._json_get") as get:
   output=Path(temp)/"result.json"
   stream=io.StringIO()
   with contextlib.redirect_stdout(stream):
    code=main(["fetch-github-package",URL.replace(COMMIT,"main"),"--destination",str(Path(temp)/"bundle"),"--output",str(output)])
   self.assertEqual(code,1);self.assertEqual(json.loads(output.read_text())["status"],"unsupported");get.assert_not_called()

 def transport(self,raw=b"# Demo\nUse supplied text only.\n",extra=None):
  ident=blob(raw);root="b"*40;skills="c"*40;skill="d"*40
  entries=[{"path":"SKILL.md","mode":"100644","type":"blob","sha":ident,"size":len(raw)}]
  if extra:entries.append(extra)
  data={
   f"/git/commits/{COMMIT}":{"sha":COMMIT,"tree":{"sha":root}},
   f"/git/trees/{root}":{"sha":root,"truncated":False,"tree":[{"path":"skills","type":"tree","mode":"040000","sha":skills}]},
   f"/git/trees/{skills}":{"sha":skills,"truncated":False,"tree":[{"path":"demo","type":"tree","mode":"040000","sha":skill}]},
   f"/git/trees/{skill}?recursive=1":{"sha":skill,"truncated":False,"tree":entries},
   f"/git/blobs/{ident}":{"sha":ident,"size":len(raw),"encoding":"base64","content":base64.b64encode(raw).decode()}}
  calls=[]
  def get(url):
   calls.append(url)
   suffix=url.split("/repos/demo/repo",1)[1]
   value=data[suffix]
   if isinstance(value,Exception):raise value
   return value
  return data,calls,get
 def test_pinned_directory_fetches_complete_bytes_and_keeps_provenance_outside_package(self):
  data,calls,get=self.transport()
  with tempfile.TemporaryDirectory() as temp,patch("ach.github_package._json_get",side_effect=get):
   dest=Path(temp)/"bundle";result=fetch_github_package(URL,dest)
   self.assertEqual(result["status"],"fetched");self.assertFalse(result["readable"])
   self.assertEqual((dest/"package/SKILL.md").read_bytes(),b"# Demo\nUse supplied text only.\n")
   self.assertEqual(sorted(f.name for f in (dest/"package").iterdir()),["SKILL.md"])
   manifest=json.loads((dest/"provenance.json").read_text())
   self.assertEqual(manifest["commit"],COMMIT);self.assertEqual(len(manifest["files"]),1)
   self.assertEqual(len(calls),5)
 def test_branch_foreign_host_and_parent_path_are_unsupported_without_requests(self):
  for url in [URL.replace(COMMIT,"main"),URL.replace("github.com","example.invalid"),URL+"/../escape",URL+"?token=x"]:
   with self.subTest(url=url),tempfile.TemporaryDirectory() as temp,patch("ach.github_package._json_get") as get:
    result=fetch_github_package(url,Path(temp)/"bundle")
    self.assertEqual(result["status"],"unsupported");get.assert_not_called()
 def test_missing_and_denied_stop_without_retry_or_partial_bundle(self):
  for code,status in [(404,"missing"),(403,"access_denied"),(429,"access_denied")]:
   with self.subTest(code=code),tempfile.TemporaryDirectory() as temp,patch("ach.github_package._json_get",side_effect=HTTPError("https://api.github.com",code,"error",{},None)) as get:
    dest=Path(temp)/"bundle";result=fetch_github_package(URL,dest)
    self.assertEqual(result["status"],status);self.assertEqual(get.call_count,1);self.assertFalse(dest.exists())
 def test_truncated_tree_symlink_and_opaque_bytes_never_produce_a_partial_package(self):
  cases=[("truncated",None),("link",{"path":"linked","type":"blob","mode":"120000","sha":"e"*40,"size":3}),("opaque",None)]
  for kind,extra in cases:
   data,calls,get=self.transport(raw=b"\x00binary" if kind=="opaque" else b"# Demo\n",extra=extra)
   if kind=="truncated":data["/git/trees/"+"d"*40+"?recursive=1"]["truncated"]=True
   with self.subTest(kind=kind),tempfile.TemporaryDirectory() as temp,patch("ach.github_package._json_get",side_effect=get):
    dest=Path(temp)/"bundle";r=fetch_github_package(URL,dest)
    self.assertEqual(r["status"],"processing_pending" if kind=="opaque" else "unsupported");self.assertFalse(dest.exists())
 def test_blob_mismatch_and_budget_are_explicit(self):
  for kind in ["hash","budget"]:
   data,calls,get=self.transport()
   if kind=="hash":
    key=next(k for k in data if "/blobs/" in k);data[key]["content"]=base64.b64encode(b"changed").decode()
   else:data["/git/trees/"+"d"*40+"?recursive=1"]["tree"][0]["size"]=2_000_001
   with self.subTest(kind=kind),tempfile.TemporaryDirectory() as temp,patch("ach.github_package._json_get",side_effect=get):
    dest=Path(temp)/"bundle";r=fetch_github_package(URL,dest)
    self.assertEqual(r["status"],"unavailable" if kind=="hash" else "processing_pending")
    self.assertFalse(dest.exists())
 def test_existing_destination_is_never_overwritten(self):
  with tempfile.TemporaryDirectory() as temp,patch("ach.github_package._json_get") as get:
   dest=Path(temp)/"bundle";dest.mkdir();(dest/"keep").write_text("keep")
   result=fetch_github_package(URL,dest)
   self.assertEqual(result["status"],"unavailable");get.assert_not_called();self.assertEqual((dest/"keep").read_text(),"keep")
