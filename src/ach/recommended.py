"""A resumable host-Agent review queue, not a model service or shared approval list."""
from collections import Counter
import copy
import json
from importlib.resources import files
from pathlib import Path
import re

from .package_review import STANDARD, _digest, inspect_package
from .reviewed_library import ReviewedLibrary, _json, _component


def recommended_profile():
    return json.loads(files("ach").joinpath("resources","recommended-workbuddy.json").read_text(encoding="utf-8"))


class RecommendedStart:
    def __init__(self, root, *, profile=None):
        self.library=ReviewedLibrary(Path(root))
        self.profile=copy.deepcopy(profile if profile is not None else recommended_profile())
        _component(self.profile["id"])
        for item in self.profile["packages"]:
            plural="experts" if item["type"]=="expert" else "skills"
            if item["type"] not in {"expert","skill"} or item["path"]!=plural+"/"+_component(item["id"]):
                raise ValueError("invalid recommended package identity")
        self.base=self.library.inbox.base/"recommended-runs"

    def prepare(self, source_directory):
        source=Path(source_directory).absolute()
        run_id=_digest([self.profile,_digest(STANDARD),str(source)])
        items=[]
        for definition in self.profile["packages"]:
            path=source/definition["path"]
            packet=inspect_package(path,capability_type=definition["type"])
            actual={f["path"]:f["sha256"] for f in packet["files"]}
            expected=definition["files"]
            if packet["inventory_issues"]:
                row=self.library._pending_source(packet,definition["id"],definition["type"])
            elif actual!=expected:
                row={"status":"needs_source","formal_library_entry":False,"security_assessment":"not_assessed",
                     "issues":["Selected source does not match the profile's complete fixed-commit file manifest."],
                     "missing_files":sorted(expected.keys()-actual.keys()),"extra_files":sorted(actual.keys()-expected.keys()),
                     "changed_files":sorted(n for n in actual.keys()&expected.keys() if actual[n]!=expected[n])}
            else:
                try:
                    row=self.library.prepare(path,definition["type"],definition["id"],source_identity={
                        "kind":"fixed_recommended_snapshot","locator":self.profile["source"]["repository"],
                        "commit":self.profile["source"]["commit"],"package":definition["path"],
                        "provenance_status":"exact original file hashes matched packaged fixed-source manifest; not an approval"})
                except (OSError,ValueError) as error:
                    row={"status":"processing_pending","formal_library_entry":False,"security_assessment":"not_assessed",
                         "issues":[str(error)]}
            items.append({**row,"capability_id":definition["id"],"capability_type":definition["type"],
                          "package":definition["path"],"task_reason":definition["task_reason"]})
        run={"run_id":run_id,"profile_id":self.profile["id"],"profile_digest":_digest(self.profile),
             "standard_digest":_digest(STANDARD),"source_directory":str(source),"items":items,"preapproved":False}
        _json(self.library.inbox._safe(self.base/(run_id+".json")),run)
        return self.queue(run_id)

    def queue(self, run_id, limit=1):
        if not isinstance(run_id,str) or re.fullmatch('[0-9a-f]{64}',run_id) is None:
            raise ValueError("invalid recommended run ID")
        if type(limit) is not int or not 1<=limit<=5:raise ValueError("queue limit must be 1..5")
        run=json.loads(self.library.inbox._safe(self.base/(run_id+".json")).read_text())
        if run["profile_digest"]!=_digest(self.profile) or run["standard_digest"]!=_digest(STANDARD):
            raise ValueError("profile or standard changed; explicitly prepare a current run")
        items=[];pending=[]
        for original in run["items"]:
            row=copy.deepcopy(original)
            if row.get("import_id"):
                try:
                    metadata=self.library._metadata(row["import_id"])
                    review=self.library.inbox.review_package(metadata["package_id"])
                    # Refresh every derived review field, not only the queue status.
                    # The stored run was prepared before the host authored its record.
                    row.update(review)
                    verdict=review["content_verdict"]
                    row["review_record_available"]=review["review"] is not None
                    if verdict=="passed":
                        try:
                            current=self.library.read(row["capability_id"],row["capability_type"])
                            same=current["review"]["asset_digest"]==review["asset_digest"]
                            row.update(status="admitted" if same else "conflict",formal_library_entry=same,readable=same,
                                       review_scope=current["review"]["review_scope"],coverage=current["review"]["coverage"],
                                       runtime_core=current["review"]["core"],runtime_observations_supplied=False)
                        except (OSError,ValueError):
                            row.update(status="admission_pending",formal_library_entry=False,readable=False,
                                       issues=["Current passing review exists but a matching formal entry is unavailable; inspect the prior admission result, do not blindly retry writes."])
                    else:
                        row.update(status=verdict,formal_library_entry=False,coverage=review["coverage"],issues=review["issues"])
                        if verdict=="needs_review" and review["review"] is None:
                            pending.append({"import_id":row["import_id"],"capability_id":row["capability_id"],
                                            "capability_type":row["capability_type"],"task_reason":row["task_reason"]})
                except (OSError,ValueError) as error:
                    row.update(status="needs_source",formal_library_entry=False,issues=[str(error)])
            row.pop("review",None)
            items.append(row)
        counts=dict(Counter(row["status"] for row in items))
        return {**run,"items":items,"counts":counts,"next":pending[:limit],"remaining_review_count":len(pending),
                "review_queue_exhausted":not pending,"preapproved":False,"all_entries_ready":None,
                "runtime_note":"Admission is content scope only. Use read_reviewed_capability with actual task/host observations; no runtime probing or permissions are inferred.",
                "host_agent_steps":["Take next item; get_package_review_request; read all textual behavior and assess every retained attachment role.",
                                    "Author truthful current record; submit_package_review directly. No per-item human JSON transfer.",
                                    "Inspect actual result and continue queue; preserve blocked/incomplete/processing/source gaps, do not force pass.",
                                    "When queue exhausted, report all states and exercise suitable admitted cores in new MCP sessions."]}
