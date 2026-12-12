"""Bounded Git metadata listing; never fetches package blobs or admits content."""
from __future__ import annotations

import hashlib
import json
from urllib.error import HTTPError, URLError
from urllib.parse import quote

from . import github_package as github


def list_github_packages(collection_url: str, *, capability_type="skill", offset=0, limit=50):
    result = {"status": "unavailable", "inventory_complete": False, "items": [],
              "source_url": collection_url, "package_bodies_downloaded": False,
              "local_status_checked": False, "local_inventory_tool": "get_maintainer_library_status",
              "scope": "上游固定版本的目录清单。not_downloaded 表示本次只列目录，未查询本地库存或授权状态。",
              "formal_library_entry": False, "execution_authorized": False}
    try:
        if capability_type not in {"skill", "expert"}:
            raise github.FetchProblem("unsupported", "select skill or expert explicitly")
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 100:
            raise github.FetchProblem("unsupported", "offset must be nonnegative and limit must be 1..100")
        owner, repo, commit, collection = github._parse(collection_url)
        if collection != {"skill": "skills", "expert": "experts"}[capability_type]:
            raise github.FetchProblem("unsupported", "select the fixed snapshot's top-level skills/ or experts/ collection")
        api = f"https://api.github.com/repos/{owner}/{repo}"
        obj = github._json_get(api + "/git/commits/" + commit)
        if obj.get("sha") != commit:
            raise github.FetchProblem("unavailable", "commit response does not match requested commit")

        def tree(ident):
            ident = github._sha(ident)
            value = github._json_get(api + "/git/trees/" + ident)
            if value.get("sha") != ident or value.get("truncated") is not False or not isinstance(value.get("tree"), list):
                raise github.FetchProblem("needs_source", "incomplete, truncated or unbound source inventory")
            if not all(isinstance(member, dict) for member in value["tree"]):
                raise github.FetchProblem("unavailable", "invalid tree member metadata")
            return value["tree"]

        matches = [v for v in tree(obj["tree"]["sha"]) if v.get("path") == collection]
        if not matches:
            raise github.FetchProblem("missing", "selected collection does not exist at this commit")
        if len(matches) != 1 or matches[0].get("type") != "tree" or matches[0].get("mode") != "040000":
            raise github.FetchProblem("unsupported", "collection must be a regular Git tree")
        tree_sha = github._sha(matches[0]["sha"])
        rows, seen = [], set()
        for member in tree(tree_sha):
            name = github._member(member.get("path"))
            if "/" in name or name in seen:
                raise github.FetchProblem("unavailable", "duplicate or nested collection member")
            seen.add(name)
            ident = github._sha(member.get("sha"))
            if member.get("type") == "blob" and member.get("mode") in {"100644", "100755"}:
                continue  # Collection-level files are not package directories.
            regular = member.get("type") == "tree" and member.get("mode") == "040000"
            rows.append({"directory": collection + "/" + name, "capability_type": capability_type,
                         "tree_sha": ident, "status": "not_downloaded" if regular else "unsupported",
                         "source_url": collection_url + "/" + quote(name, safe="") if regular else None})
        rows.sort(key=lambda row: row["directory"])
        if offset > len(rows):
            raise github.FetchProblem("unsupported", "offset exceeds source inventory")
        result.update(status="listed", inventory_complete=True, commit=commit, collection=collection,
                      tree_sha=tree_sha, total=len(rows), offset=offset, limit=limit,
                      next_offset=offset + limit if offset + limit < len(rows) else None,
                      items=rows[offset:offset + limit],
                      inventory_digest=hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest())
    except HTTPError as error:
        result.update(status="missing" if error.code == 404 else "access_denied" if error.code in {401, 403, 429}
                      else "unavailable", detail=f"GitHub HTTP {error.code}; stop without retry or alternate route")
    except github.FetchProblem as error:
        result.update(status=error.status, detail=str(error))
    except (OSError, URLError, ValueError, TypeError, KeyError) as error:
        result.update(status="unavailable", detail=f"source inventory unavailable: {type(error).__name__}")
    return result
