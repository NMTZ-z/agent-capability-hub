"""User-directed Agent review admission into the existing file-backed Library."""
from __future__ import annotations

from contextlib import contextmanager
import copy
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import uuid

from .attachment_policy import processing_requirements
from .importer.workbuddy import _find_expert_body, _find_skill_body
from .package_intake import PackageInbox
from .package_review import STANDARD, inspect_package, review_package, _digest, _read_regular
from .registry.indexer import index_repository
from .registry.manifest import load_capability
from .registry.store import CapabilityStore


class AdmissionBusy(ValueError):
    """A lock conflict invalidates the whole read, not one catalog entry."""


def _fsync_directory(path):
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) |
                         getattr(os, "O_NOFOLLOW", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _mkdirs_durable(path):
    path = Path(path)
    missing = []
    current = path
    while True:
        if current.is_symlink():
            raise ValueError("directory symlink refused")
        if current.exists():
            if not current.is_dir():
                raise ValueError("directory path is not a directory")
            break
        missing.append(current)
        if current.parent == current:
            raise OSError("directory root does not exist")
        current = current.parent
    for directory in reversed(missing):
        try:
            directory.mkdir()
        except FileExistsError:
            pass
        if directory.is_symlink() or not directory.is_dir():
            raise ValueError("directory path changed during creation")
        _fsync_directory(directory.parent)


def _fsync_directory_tree(path):
    path = Path(path)

    def raise_walk_error(error):
        raise error

    for directory, dirs, _ in os.walk(path, topdown=False, followlinks=False, onerror=raise_walk_error):
        current = Path(directory)
        if current.is_symlink():
            raise ValueError("directory symlink refused")
        if any((current / name).is_symlink() for name in dirs):
            raise ValueError("directory symlink refused")
        _fsync_directory(current)


def _json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _component(value):
    if not isinstance(value, str) or re.fullmatch("[a-z0-9][a-z0-9-]{0,127}", value) is None:
        raise ValueError("capability ID must be a lowercase slug, up to 128 characters")
    return value


def _manifest(ident, kind, name, body, *, formal=False, digest="", standard_digest="", origin=None, available=True):
    fields = {"id":ident, "type":kind, "name":name, "description":"Reviewed guidance: "+name,
              "body":body, "trust_level":"reviewed" if formal else "unreviewed",
              "source":"agent-reviewed-import", "source_id":ident, "version":"1.0.0"}
    text = "\n".join(k+" = "+json.dumps(v, ensure_ascii=False) for k,v in fields.items())+"\n"
    if formal:
        text += '\n[catalog]\nstatus = ' + json.dumps("enabled" if available else "suspended") + '\nreadiness = "unknown"\nexecution_mode = "prompt_only"\n'
        metadata = {"admission_kind":"agent_review_v1", "review_scope":"guidance_only",
                    "asset_digest":digest, "standard_digest":standard_digest,
                    "review_record":"review.json", "reviewed_package":"package",
                    "source_locator":str((origin or {}).get("locator","")),
                    "source_commit":str((origin or {}).get("commit",""))}
        text += "\n[source_metadata]\n"+"\n".join(k+" = "+json.dumps(v, ensure_ascii=False) for k,v in metadata.items())+"\n"
        text += "\n[compatibility]\nread_only_mcp = true\n"
    return text


class ReviewedLibrary:
    """Trusted host controller; package contents never select or supply approval."""

    def __init__(self, root: Path):
        self.inbox = PackageInbox(root)
        self.root = self.inbox.root
        self.requests = self.inbox.base / "imports"

    @contextmanager
    def _locked(self, lock_name="admission.lock", *, shared=False):
        if (lock_name not in {"admission.lock", "onboarding.lock", "source-update.lock"}
                and not re.fullmatch(r"background-[0-9a-f]{64}\.lock", lock_name)):
            raise ValueError("unsupported library lock")
        self.inbox._safe(self.inbox.base).mkdir(parents=True, exist_ok=True)
        lock = self.inbox._safe(self.inbox.base / lock_name)
        # Keep one stable inode: unlinking a flock file lets another process
        # create a second lock while a waiter still holds the original inode.
        # Kernel locks are released on process death, unlike an O_EXCL sentinel.
        descriptor = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            try:
                mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
                fcntl.flock(descriptor, mode | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise AdmissionBusy("an admission writer is active; do not automatically retry writes") from error
            try:
                yield descriptor
            finally:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)

    def _metadata(self, import_id):
        if not isinstance(import_id, str) or re.fullmatch("[0-9a-f]{64}", import_id) is None:
            raise ValueError("invalid import ID")
        path = self.inbox._safe(self.requests / (import_id+".json"))
        value = json.loads(path.read_text())
        if value.get("import_id") != import_id:
            raise ValueError("import metadata binding changed")
        _component(value["capability_id"])
        if value["capability_type"] not in {"skill", "expert"}:
            raise ValueError("unsupported capability type")
        return value

    def _result(self, metadata, result):
        return {**result, "import_id":metadata["import_id"], "capability_id":metadata["capability_id"],
                "capability_type":metadata["capability_type"], "source_identity":copy.deepcopy(metadata["source_identity"]),
                "status":result["content_verdict"], "formal_library_entry":False,
                "execution_authorized":False}

    def _pending_source(self, inventory, ident, kind):
        requirements=processing_requirements(inventory)
        processing=any(r["category"] in {"capacity","specialized_attachment_review"} for r in requirements)
        return {"status":"processing_pending" if processing else "needs_source",
                "content_verdict":"not_assessed", "security_assessment":"not_assessed",
                "issues":inventory["inventory_issues"],"processing_requirements":requirements,
                "formal_library_entry":False,"execution_authorized":False,
                "capability_id":ident,"capability_type":kind,"snapshot_complete":False}

    def prepare(self, source: Path, capability_type="skill", capability_id=None, *, source_identity=None):
        if capability_type not in {"skill", "expert"}:
            raise ValueError("only Skill and Expert guidance imports are supported")
        source = Path(source)
        ident = _component(capability_id or re.sub("[^a-z0-9-]+", "-", source.name.lower()).strip("-"))
        inventory = inspect_package(source,capability_type=capability_type)
        # A raw Expert may not use SKILL.md; all other coverage failures remain blocking.
        nonformat = [x for x in inventory["inventory_issues"] if x not in inventory["format_issues"]]
        if nonformat:
            return self._pending_source(inventory,ident,capability_type)
        if inventory["format_issues"] and any(f["path"]=="manifest.toml" for f in inventory["files"]):
            return self._pending_source(inventory,ident,capability_type)
        selected = (_find_skill_body(source) if capability_type=="skill" else _find_expert_body(source))
        if not inventory["format_issues"] and (source/"manifest.toml").exists():
            selected = source / inventory["entry_file"]
        if selected is None:
            return {"status":"needs_source", "security_assessment":"not_assessed", "issues":["no supported complete guidance entry"], "formal_library_entry":False,
                    "execution_authorized":False, "capability_id":ident, "capability_type":capability_type}
        entry = selected.relative_to(source).as_posix()
        if entry not in {f["path"] for f in inventory["files"]}:
            raise ValueError("selected body was not covered by the package inventory")
        identity = copy.deepcopy(source_identity or {"kind":"local_directory","locator":str(source.absolute())})
        with self._locked():
            # Wrapper metadata is explicit controller data. Every original file remains byte-for-byte under source/.
            with tempfile.TemporaryDirectory(prefix="ach-review-source-") as temporary:
                wrapper = Path(temporary)/"wrapper";wrapper.mkdir()
                for item in inventory["files"]:
                    target = wrapper/"source"/item["path"]
                    target.parent.mkdir(parents=True,exist_ok=True)
                    raw=_read_regular(source,item["path"],item["bytes"])
                    if len(raw)!=item["bytes"] or hashlib.sha256(raw).hexdigest()!=item["sha256"]:
                        raise ValueError("source changed during byte-preserving wrapper creation")
                    target.write_bytes(raw)
                (wrapper/"manifest.toml").write_text(_manifest(ident,capability_type,ident,"source/"+entry))
                result = self.inbox.import_package(wrapper)
            if not result.get("package_id"):
                return {"status":"processing_pending" if any(r["category"] in {"capacity","specialized_attachment_review"} for r in result.get("processing_requirements",[])) else "needs_source",
                        "security_assessment":"not_assessed","issues":result["issues"],"processing_requirements":result.get("processing_requirements",[]),
                        "formal_library_entry":False,"execution_authorized":False,"capability_id":ident,"capability_type":capability_type}
            package_id = result["package_id"]
            import_id = _digest([package_id,capability_type,ident])
            metadata = {"import_id":import_id,"package_id":package_id,"capability_id":ident,
                        "capability_type":capability_type,"entry_file":"source/"+entry,
                        "source_identity":identity,"source_files":{f["path"]:f["sha256"] for f in inventory["files"]}}
            _json(self.inbox._safe(self.requests/(import_id+".json")),metadata)
            if result["content_verdict"]=="passed":
                return self._admit(metadata,result)
            return self._result(metadata,result)

    def request(self, import_id):
        metadata = self._metadata(import_id)
        return {**self.inbox.review_request(metadata["package_id"]),
                "import_id":import_id, "capability_id":metadata["capability_id"],
                "capability_type":metadata["capability_type"],"source_identity":metadata["source_identity"],
                "admission_scope":"user-requested persistent local guidance; never runtime permission"}

    def submit(self, import_id, record, *, host=None, action_permissions=None):
        with self._locked():
            metadata = self._metadata(import_id)
            result = self.inbox.review_package(metadata["package_id"],lambda packet:copy.deepcopy(record),
                         force=True,host=host,action_permissions=action_permissions)
            attempt = self.inbox._safe(self.inbox.base/"review-attempts"/import_id/(uuid.uuid4().hex+".json"))
            _json(attempt,{"import_id":import_id,"record":copy.deepcopy(record),
                           "content_verdict":result["content_verdict"],"issues":result["issues"]})
            if result["content_verdict"]!="passed":
                # A valid new review supersedes a previous pass of these exact bytes.
                # Invalid records never replace the last valid persisted review.
                target=self.inbox._safe(self.root/"library"/("skills" if metadata["capability_type"]=="skill" else "experts")/metadata["capability_id"])
                if result.get("review") and target.exists() and self._same_existing(target,metadata,result):
                    return self._refresh_existing(target,metadata,result)
                return self._result(metadata,result)
            return self._admit(metadata,result)

    def submit_many(self, rows, *, host=None, action_permissions=None):
        results=[]
        for row in rows:
            try:
                results.append(self.submit(row["import_id"],row["record"],host=host,action_permissions=action_permissions))
            except (OSError,ValueError,KeyError) as error:
                results.append({"status":"needs_review","formal_library_entry":False,"execution_authorized":False,
                                "issues":[str(error)],"import_id":row.get("import_id")})
        return results

    def prepare_workbuddy(self, source: Path, *, source_identity=None):
        source=Path(source)
        collections = [source / plural for plural in ("experts", "skills")]
        if (source.is_symlink() or not source.is_dir()
                or any(p.is_symlink() or (p.exists() and not p.is_dir()) for p in collections)
                or not any(p.is_dir() for p in collections)):
            raise ValueError("Select the snapshot root containing experts/ or skills/ (or both); use prepare_package_import for a single selected package.")
        items=[]
        for plural,kind in [("experts","expert"),("skills","skill")]:
            parent=source/plural
            if not parent.is_dir() or parent.is_symlink():
                continue
            for package in sorted(parent.iterdir()):
                if package.is_dir() and not package.is_symlink():
                    try:
                        items.append(self.prepare(package,kind,source_identity={
                            **(source_identity or {"kind":"local_workbuddy_snapshot","locator":str(source.absolute())}),
                            "package":plural+"/"+package.name}))
                    except (OSError,ValueError) as error:
                        items.append({"status":"needs_source","security_assessment":"not_assessed","capability_type":kind,"capability_id":package.name,
                                      "issues":[str(error)],"formal_library_entry":False,"execution_authorized":False})
        if not items:
            raise ValueError("The selected snapshot contains no Skill or Expert package directories; nothing was admitted.")
        return {"total":len(items),"items":items,"admitted":sum(r["status"]=="admitted" for r in items),
                "needs_review":sum(r["status"]=="needs_review" for r in items),
                "unsupported":sum(r["status"]=="unsupported" for r in items),
                "processing_pending":sum(r["status"]=="processing_pending" for r in items),
                "needs_source":sum(r["status"]=="needs_source" for r in items)}

    def prepare_url(self, url, capability_type="skill", capability_id=None):
        from .github_package import fetch_github_package
        self.inbox._safe(self.inbox.base/"downloads").mkdir(parents=True,exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="github-",dir=self.inbox.base/"downloads") as directory:
            fetched=fetch_github_package(url,Path(directory)/"bundle",capability_type=capability_type)
            if fetched["status"]!="fetched":
                return fetched
            provenance=json.loads(Path(fetched["provenance_path"]).read_text())
            return self.prepare(Path(fetched["package_path"]),capability_type,
                 capability_id or provenance["directory"].rstrip("/").split("/")[-1],
                 source_identity={"kind":"github_fixed_commit","locator":url,"commit":provenance["commit"],
                                  "tree_sha":provenance["tree_sha"],"files":provenance["files"]})

    def _reindex(self):
        database=self.inbox._safe(self.root/"registry/capabilities.db")
        with CapabilityStore(database) as store:
            return store.rebuild(index_repository(self.root))

    def _same_existing(self, target, metadata, result):
        """Check immutable package identity independently of a possibly stale review."""
        try:
            capability=load_capability(target,self.root)
            origin=json.loads(self.inbox._safe(target/"origin.json").read_text())
            packet=inspect_package(self.inbox._safe(target/"package"))
            return (capability.source_metadata.get("admission_kind")=="agent_review_v1"
                    and capability.id==metadata["capability_id"] and capability.type==metadata["capability_type"]
                    and origin["package_id"]==result["asset_digest"]==packet["asset_digest"])
        except (OSError,ValueError,KeyError):
            return False

    def _refresh_existing(self, target, metadata, result):
        """Persist the current valid review; package bytes and original provenance stay immutable."""
        available=result["content_verdict"]=="passed"
        origin=json.loads(self.inbox._safe(target/"origin.json").read_text())
        review_path=self.inbox._safe(target/"review.json")
        current=json.loads(review_path.read_text())
        manifest_path=self.inbox._safe(target/"manifest.toml")
        manifest=_manifest(metadata["capability_id"],metadata["capability_type"],metadata["capability_id"],
            "package/"+metadata["entry_file"],formal=True,digest=result["asset_digest"],
            standard_digest=result["standard_digest"],origin=origin["source_identity"],available=available)
        changed=current!=result["review"] or manifest_path.read_text()!=manifest
        base={**self._result(metadata,result),"formal_library_entry":True,
              "library_path":str(target.relative_to(self.root)),"review_updated":changed,
              "changed":changed,"catalog_status":"enabled" if available else "suspended"}
        try:
            if changed:
                # Write the review first: a new risk blocks typed reads even if indexing fails.
                _json(review_path,result["review"])
                with tempfile.NamedTemporaryFile(mode="w",encoding="utf-8",dir=target,delete=False) as stream:
                    temporary=Path(stream.name)
                    try:
                        stream.write(manifest);stream.flush();os.fsync(stream.fileno())
                    except BaseException:
                        temporary.unlink(missing_ok=True);raise
                try:os.replace(temporary,manifest_path)
                finally:temporary.unlink(missing_ok=True)
            self._reindex()
        except Exception as error:
            # Keep the latest valid review fail-closed. A later server start rebuilds the index.
            return {**base,"status":"admission_failed","issues":[str(error)]}
        return {**base,"status":"admitted" if available else result["content_verdict"]}

    def _admit(self, metadata, result):
        ident=metadata["capability_id"];kind=metadata["capability_type"]
        parent=self.inbox._safe(self.root/"library"/("skills" if kind=="skill" else "experts"))
        target=self.inbox._safe(parent/ident)
        release_target=self.inbox._safe(self.root/".maintainer-library"/"entries"/("skills" if kind=="skill" else "experts")/ident)
        if release_target.exists():
            return {**self._result(metadata,result),"status":"conflict","issues":["existing maintainer release entry is not overwritten"]}
        if target.exists():
            if not self._same_existing(target,metadata,result):
                return {**self._result(metadata,result),"status":"conflict","issues":["existing library entry is not overwritten"]}
            return self._refresh_existing(target,metadata,result)
        parent.mkdir(parents=True,exist_ok=True)
        built=False
        try:
            with tempfile.TemporaryDirectory(prefix="formal-",dir=self.inbox.base) as temporary:
                build=Path(temporary)/"asset";build.mkdir()
                shutil.copytree(self.inbox._package_path(metadata["package_id"]),build/"package")
                _json(build/"review.json",result["review"])
                _json(build/"origin.json",metadata)
                (build/"manifest.toml").write_text(_manifest(ident,kind,ident,"package/"+metadata["entry_file"],
                    formal=True,digest=result["asset_digest"],standard_digest=result["standard_digest"],
                    origin=metadata["source_identity"]))
                load_capability(build,Path(temporary))
                if target.exists():
                    raise ValueError("library target appeared during admission")
                os.rename(build,target);built=True
            self._reindex()
        except Exception as error:
            if built:
                shutil.rmtree(target)
                try:self._reindex()
                except Exception:pass
            return {**self._result(metadata,result),"status":"admission_failed","issues":[str(error)]}
        return {**self._result(metadata,result),"status":"admitted","formal_library_entry":True,
                "library_path":str(target.relative_to(self.root)),"changed":True}

    def matching_description(self, capability):
        """Read the purpose bound to the catalog. The selected package is checked by read()."""
        path = self.inbox._safe(self.root / capability.asset_path / "review.json")
        if not path.is_file():
            raise ValueError("missing reviewed purpose")
        record = json.loads(path.read_text())
        metadata = capability.source_metadata
        if (not isinstance(record, dict)
                or record.get("asset_digest") != metadata.get("asset_digest")
                or record.get("standard_digest") != metadata.get("standard_digest")
                or record.get("standard_digest") != _digest(STANDARD)
                or not isinstance(record.get("usable_core"), str)
                or not record["usable_core"].strip()):
            raise ValueError("reviewed purpose is stale or invalid")
        return record["usable_core"]

    def read(self, capability_id, capability_type, *, host=None, action_permissions=None):
        ident=_component(capability_id)
        if capability_type not in {"skill","expert"}:
            raise ValueError("only Skill and Expert guidance are supported")
        directory=self.inbox._safe(self.root/"library"/("skills" if capability_type=="skill" else "experts")/ident)
        capability=load_capability(directory,self.root)
        if capability.source_metadata.get("admission_kind")!="agent_review_v1":
            raise ValueError("not a reviewed-import capability")
        package=self.inbox._safe(directory/"package")
        record=json.loads(self.inbox._safe(directory/"review.json").read_text())
        metadata=json.loads(self.inbox._safe(directory/"origin.json").read_text())
        packet=inspect_package(package)
        if packet["asset_digest"]!=metadata["package_id"]:
            raise ValueError("reviewed package changed; review current bytes again")
        result=review_package(package,lambda packet:record,host=host,action_permissions=action_permissions)
        if result["content_verdict"]!="passed":
            raise ValueError("current reviewed guidance is unavailable: "+str(result["issues"]))
        entry=next(f for f in packet["files"] if f["path"]==metadata["entry_file"])
        return {**capability.to_dict(),"body":entry["text"],"files":packet["files"],"review":result,
                "source_identity":metadata["source_identity"],"formal_library_entry":True,
                "execution_authorized":False,"admission_scope":"guidance_under_existing_host_permissions"}
