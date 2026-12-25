"""Bounded resource reads using the same trust and version checks as typed reads."""
from __future__ import annotations

import base64
import hashlib
from pathlib import Path

from .feedback import capability_read_metadata
from .local_git_source import read_regular, relative_path
from .maintainer_library import MaintainerLibrary
from .registry.store import CapabilityStore
from .review_choice_library import ReviewChoiceLibrary
from .reviewed_library import AdmissionBusy, ReviewedLibrary, _component


def read_capability(root, capability_id, expected_type, agent=None, *, require_guidance=True, read_binding=None):
    if (isinstance(read_binding, dict) and isinstance(read_binding.get("manifest_digest"), str)
            and expected_type in {"skill", "expert"}):
        if "release_id" in read_binding and "version" not in read_binding:
            value = MaintainerLibrary(root).read(capability_id, expected_type)
            if capability_binding(value) != read_binding:
                raise ValueError("read binding changed or incomplete; read the capability again")
            return {**value, **capability_read_metadata(
                MaintainerLibrary._capability(value), agent, read_binding=read_binding)}
        review_library = ReviewChoiceLibrary(root)
        value = review_library.read(
            capability_id, expected_type, require_guidance=require_guidance,
            manifest_digest=read_binding["manifest_digest"])
        if capability_binding(value) != read_binding:
            raise ValueError("read binding changed or incomplete; read the capability again")
        return {**value, **capability_read_metadata(
            ReviewChoiceLibrary._capability(value), agent, read_binding=read_binding)}
    if expected_type in {"skill", "expert"}:
        review_library = ReviewChoiceLibrary(root)
        item_id = ("skills/" if expected_type == "skill" else "experts/") + capability_id
        if item_id in review_library._active_state()["items"]:
            value = review_library.read(capability_id, expected_type, require_guidance=require_guidance)
            return {**value, **capability_read_metadata(
                ReviewChoiceLibrary._capability(value), agent, read_binding=capability_binding(value))}
    with CapabilityStore(Path(root) / "registry" / "capabilities.db") as store:
        result = store.get(capability_id, expected_type)
    if result is None and expected_type in {"skill", "expert"}:
        try:
            value = ReviewChoiceLibrary(root).read(capability_id, expected_type, require_guidance=require_guidance)
            capability = ReviewChoiceLibrary._capability(value)
        except AdmissionBusy:
            raise
        except (OSError, ValueError, KeyError, StopIteration):
            value = MaintainerLibrary(root).read(capability_id, expected_type)
            capability = MaintainerLibrary._capability(value)
        return {**value, **capability_read_metadata(capability, agent, read_binding=capability_binding(value))}
    if result is None or result.type != expected_type:
        raise ValueError(f"{expected_type} not found: {capability_id}")
    if result.source_metadata.get("admission_kind") == "agent_review_v1":
        return {**ReviewedLibrary(root).read(capability_id, expected_type), **capability_read_metadata(result, agent)}
    return {**result.to_dict(), **capability_read_metadata(result, agent)}


def capability_binding(value):
    binding = {"id": value["id"], "type": value["type"]}
    if "manifest_digest" in value:
        binding["manifest_digest"] = value["manifest_digest"]
        field = "version" if "version" in value else "release_id"
        binding[field] = value[field]
    else:
        binding["version"] = value["version"]
    return binding


def read_resource(root, capability_id, capability_type, read_binding, *, path=None,
                  offset=0, limit=8192, encoding="utf-8", agent=None):
    if capability_type not in {"skill", "expert", "workflow"}:
        raise ValueError("unsupported capability type")
    # Indexed formal IDs may be camelCase. Never transform the lookup or relax a managed path.
    mixed = isinstance(capability_id, str) and capability_id.isascii() and capability_id != capability_id.lower()
    _component(capability_id.lower() if mixed else capability_id)
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 256 <= limit <= 16384:
        raise ValueError("offset must be nonnegative and limit must be 256..16384 bytes")
    if encoding not in {"utf-8", "base64"}:
        raise ValueError("encoding must be utf-8 or explicitly base64")
    if path is not None:
        relative_path(path)
    value = read_capability(root, capability_id, capability_type, agent, read_binding=read_binding)
    if mixed and ("manifest_digest" in value or not value.get("asset_path", "").startswith("library/")):
        _component(capability_id)
    binding = capability_binding(value)
    if read_binding != binding:
        raise ValueError("read binding changed or incomplete; resolve the task again")
    executable = None
    if "catalog_source_metadata" in value:
        library = ReviewChoiceLibrary(root)
        item_id = ("skills/" if capability_type == "skill" else "experts/") + capability_id
        with library._locked(shared=True):
            job_id = binding["manifest_digest"]
            version_entry = library._version_entry(job_id, item_id)
            if (version_entry / "entry.json").exists():
                _, receipt, directory, _ = library._verify_version(job_id, item_id)
            else:
                _, manifest, selection = library._load(job_id)
                _, receipt, directory, _ = library._verify_complete(item_id, job_id, manifest, selection)
            path = path if path is not None else receipt["entry_path"]
            entry = next((f for f in receipt["acquisition_inventory"] if f["path"] == path), None)
            if entry is None:
                raise ValueError("resource is outside the verified package")
            raw, mode = read_regular(directory, path, receipt["source_plan"]["limits"]["max_file_bytes"])
            if mode != entry["mode"] or hashlib.sha256(raw).hexdigest() != entry["sha256"]:
                raise ValueError("resource changed during read")
            executable = mode == "100755"
    elif path is None:
        raw = value["body"].encode("utf-8")
        path = value.get("body_path") or None
    else:
        files = value.get("files", {})
        if isinstance(files, list):
            files = {f["path"]: f.get("text") for f in files}
        text = files.get(path)
        if text is None and path == value.get("body_path"):
            text = value["body"]
        if not isinstance(text, str):
            raise ValueError("resource is outside this capability's declared readable scope")
        raw = text.encode("utf-8")
    if offset > len(raw):
        raise ValueError("offset exceeds resource size")
    chunk = raw[offset:offset+limit]
    if encoding == "utf-8":
        try:
            body = chunk.decode("utf-8")
        except UnicodeDecodeError as error:
            if (error.reason != "unexpected end of data" or error.end != len(chunk)
                    or offset + len(chunk) == len(raw)):
                raise ValueError("not a UTF-8 text range; use base64 explicitly for binary data") from error
            chunk = chunk[:error.start]
            body = chunk.decode("utf-8")
        if "\0" in body:
            raise ValueError("binary resource requires explicit base64 encoding")
        content = {"body": body}
    else:
        content = {"data_base64": base64.b64encode(chunk).decode("ascii")}
    end = offset + len(chunk)
    return {**binding, **{key: value[key] for key in ("agent", "usage_feedback")}, "path": path, "encoding": encoding, **content, "offset": offset,
            "returned_bytes": len(chunk), "total_bytes": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(), "next_offset": end if end < len(raw) else None,
            "body_complete": offset == 0 and end == len(raw), "end_of_resource": end == len(raw),
            "requires_previous_bytes": offset > 0, "executable_bit": executable, "execution_authorized": False,
            "next_step": "Collect pages from offset 0 until next_offset is null; body_complete describes only this response. Apply within existing task permissions."}
