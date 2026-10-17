"""Anonymous, bounded reads of one fixed-commit GitHub text skill directory."""
from __future__ import annotations
import base64
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import tempfile
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlsplit
from urllib.request import Request, HTTPRedirectHandler, build_opener
from .package_review import inspect_package
from .attachment_policy import display_candidate

class FetchProblem(ValueError):
    def __init__(self, status, detail):
        super().__init__(detail)
        self.status = status

class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise FetchProblem("unsupported", "redirect refused; supply the canonical fixed-commit directory URL")

def _json_get(url):
    request = Request(url, headers={"User-Agent": "ACH-text-package-intake",
                                   "Accept": "application/vnd.github+json"})
    with build_opener(_NoRedirect()).open(request, timeout=30) as response:
        raw = response.read(3_000_001)
    if len(raw) > 3_000_000:
        raise FetchProblem("processing_pending", "GitHub response exceeds existing bounded intake capacity")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise FetchProblem("unavailable", "invalid GitHub object response")
    return value

def _sha(value):
    if not isinstance(value, str) or re.fullmatch("[0-9a-f]{40}", value) is None:
        raise FetchProblem("unavailable", "invalid Git object ID")
    return value

def _member(value):
    if not isinstance(value, str) or not value or "\\" in value or "\0" in value:
        raise FetchProblem("unsupported", "invalid package member")
    parts = value.split("/")
    if any(part in {"", ".", "..", ".git"} for part in parts) or PurePosixPath(value).is_absolute():
        raise FetchProblem("unsupported", "unsafe package member path")
    return value

def _parse(url):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc != "github.com" or parsed.query or parsed.fragment:
        raise FetchProblem("unsupported", "only canonical public https://github.com directory links are supported")
    parts = unquote(parsed.path).strip("/").split("/")
    if len(parts) < 5 or parts[2] != "tree" or not re.fullmatch("[0-9a-f]{40}", parts[3]):
        raise FetchProblem("unsupported", "a full 40-character commit and a skill directory are required; branches/tags are unsupported")
    owner, repo = parts[:2]
    if not all(re.fullmatch("[A-Za-z0-9_.-]+", x) and x not in {".", ".."} for x in (owner, repo)):
        raise FetchProblem("unsupported", "invalid GitHub repository")
    directory = _member("/".join(parts[4:]))
    if len(parts[4:]) > 8:
        raise FetchProblem("unsupported", "directory depth exceeds bounded intake")
    return owner, repo, parts[3], directory

def fetch_github_package(url: str, destination: Path, *, capability_type="skill") -> dict:
    """Fetch all selected files or no published snapshot; never import or execute."""
    result = {"status": "unavailable", "source_url": url, "readable": False,
              "execution_authorized": False, "formal_library_entry": False, "security_assessment":"not_assessed", "requests": []}
    try:
        if capability_type not in {"skill", "expert"}:
            raise FetchProblem("unsupported", "only Skill or Expert text packages are supported")
        owner, repo, commit, directory = _parse(url)
        destination = Path(destination).absolute()
        if destination.exists() or destination.is_symlink():
            raise FetchProblem("unavailable", "destination already exists; use a new selected directory")
        if any(parent.is_symlink() for parent in destination.parents):
            raise FetchProblem("unsupported", "destination ancestors must not be symlinks")
        api = f"https://api.github.com/repos/{owner}/{repo}"
        def get(suffix):
            address = api + suffix
            result["requests"].append({"url": address})
            value = _json_get(address)
            if not isinstance(value, dict):
                raise FetchProblem("unavailable", "invalid GitHub response")
            return value
        obj = get("/git/commits/" + commit)
        if obj.get("sha") != commit:
            raise FetchProblem("unavailable", "commit response does not match requested commit")
        tree_id = _sha(obj["tree"]["sha"])
        def tree(ident, recursive=False):
            value = get("/git/trees/" + ident + ("?recursive=1" if recursive else ""))
            if value.get("sha") != ident or value.get("truncated") is not False or not isinstance(value.get("tree"), list):
                raise FetchProblem("unsupported", "incomplete, truncated or unbound directory inventory")
            return value["tree"]
        for part in directory.split("/"):
            matches = [e for e in tree(tree_id) if e.get("path") == part]
            if not matches:
                raise FetchProblem("missing", "selected directory does not exist at this commit")
            if len(matches) != 1 or matches[0].get("type") != "tree" or matches[0].get("mode") != "040000":
                raise FetchProblem("unsupported", "selected path is not a regular Git tree")
            tree_id = _sha(matches[0]["sha"])
        entries = tree(tree_id, recursive=True)
        if len(entries) > 400:
            raise FetchProblem("processing_pending", "selected package exceeds entry budget; complete partition/review planning required")
        files = []
        seen = set()
        total = 0
        for entry in entries:
            name = _member(entry.get("path"))
            if name in seen:
                raise FetchProblem("unavailable", "duplicate directory member")
            seen.add(name)
            _sha(entry.get("sha"))
            if entry.get("type") == "tree" and entry.get("mode") == "040000":
                continue
            if entry.get("type") != "blob" or entry.get("mode") not in {"100644", "100755"}:
                raise FetchProblem("unsupported", "symlinks, submodules and non-regular members are unsupported")
            size = entry.get("size")
            if type(size) is not int or size < 0:
                raise FetchProblem("unavailable", "invalid Git blob size")
            total += size
            files.append(entry)
        if len(files) > 100 or total > 2_000_000:
            raise FetchProblem("processing_pending", "package exceeds 100 files or 2 MB; complete partition/review planning required, no partial approval")
        if not files:
            raise FetchProblem("missing", "selected directory has no files")
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="ach-fetch-", dir=destination.parent) as temporary:
            bundle = Path(temporary) / "bundle"
            package = bundle / "package"
            package.mkdir(parents=True)
            manifest = []
            for entry in sorted(files, key=lambda x: x["path"]):
                obj = get("/git/blobs/" + entry["sha"])
                if obj.get("sha") != entry["sha"] or obj.get("encoding") != "base64":
                    raise FetchProblem("unavailable", "unbound or unsupported blob response")
                raw = base64.b64decode("".join(obj["content"].split()), validate=True)
                actual = hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
                if len(raw) != entry["size"] or obj.get("size") != len(raw) or actual != entry["sha"]:
                    raise FetchProblem("unavailable", "blob size or Git object hash mismatch")
                try:
                    raw.decode("utf-8")
                    if b"\0" in raw:
                        raise UnicodeError()
                except UnicodeError:
                    if display_candidate(entry["path"],raw) is None:
                        raise FetchProblem("processing_pending", "retained source has opaque attachment requiring a specialized review path")
                if raw.startswith(b"version https://git-lfs.github.com/spec/v1"):
                    raise FetchProblem("unsupported", "Git LFS pointer is not complete attachment content")
                target = package / entry["path"]
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(raw)
                manifest.append({"path":entry["path"],"git_blob_sha":actual,"sha256":hashlib.sha256(raw).hexdigest(),"bytes":len(raw)})
            packet = inspect_package(package,capability_type=capability_type)
            issues = packet["inventory_issues"]
            if issues and capability_type == "expert" and issues == packet["format_issues"] and not (package/"manifest.toml").exists():
                from .importer.workbuddy import _find_expert_body
                selected = _find_expert_body(package)
                if selected is not None and selected.relative_to(package).as_posix() in {f["path"] for f in packet["files"]}:
                    issues = []
            if issues:
                raise FetchProblem("unsupported", "; ".join(issues))
            provenance = {"source_url":url,"repository":f"{owner}/{repo}","commit":commit,
                          "directory":directory,"tree_sha":tree_id,"files":manifest,
                          "asset_digest":packet["asset_digest"],"method":"anonymous HTTPS GitHub commit/tree/blob reads",
                          "requests":result["requests"],"source_executed":False}
            (bundle/"provenance.json").write_text(json.dumps(provenance,ensure_ascii=False,indent=2)+"\n")
            if destination.exists():
                raise FetchProblem("unavailable", "destination appeared during fetch")
            os.rename(bundle, destination)
        result.update(status="fetched", package_path=str(destination/"package"),
                      provenance_path=str(destination/"provenance.json"), asset_digest=packet["asset_digest"],
                      files=len(manifest), bytes=total)
    except HTTPError as error:
        result.update(status="missing" if error.code==404 else "access_denied" if error.code in {401,403,429}
                      else "unavailable", detail=f"GitHub HTTP {error.code}; stopped without retry or alternate route")
    except FetchProblem as error:
        result.update(status=error.status, detail=str(error))
    except (OSError, URLError, ValueError, TypeError, KeyError) as error:
        result.update(status="unavailable", detail=f"fetch unavailable: {type(error).__name__}: {error}")
    return result
