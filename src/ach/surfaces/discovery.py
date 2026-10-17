"""Read-only, deterministic C1 capability surface discovery.

The reader deliberately works on bytes and syntax trees.  It never imports,
executes, contacts, or writes anything from the package being inspected.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import stat
import tomllib
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Iterable, Mapping, Sequence

from .model import (
    Assessment,
    Boundary,
    Evidence,
    HashIdentity,
    PayloadIdentity,
    Provenance,
    SourceLocation,
    Surface,
    SurfaceIdentity,
    SurfaceError,
    SurfaceMap,
    TaggedValue,
    _canonical_bytes,
    surface_id,
    surface_map_from_json,
    surface_map_to_json,
)
from .provenance import evidence_revision


@dataclass(frozen=True)
class DiscoveryLimits:
    max_files: int = 256
    max_entries: int = 2048
    max_depth: int = 16
    max_file_bytes: int = 1_048_576
    max_total_bytes: int = 8_388_608

    def __post_init__(self) -> None:
        for name in ("max_files", "max_entries", "max_depth", "max_file_bytes", "max_total_bytes"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a positive integer")


@dataclass(frozen=True)
class _ReadFile:
    path: str
    data: bytes


_DOC_NAMES = {"skill.md", "playbook.md", "readme.md", "instructions.md"}
_DOC_SUFFIXES = {".md", ".markdown", ".txt", ".rst"}
_DOCUMENTED_CLI = re.compile(r"\b(memo|remindctl)\b", re.I)
_META_NAMES = {"manifest.toml", "manifest.json"}
# Canonical asset bodies are uppercase; retain lowercase aliases on case-sensitive hosts.
_PACKAGE_MARKERS = _META_NAMES | {"pyproject.toml", "package.json", "SKILL.md", "PLAYBOOK.md", "skill.md", "playbook.md"}
_CREDENTIAL = re.compile(r"(?:^|[._-])(credential|credentials|secret|secrets|token|password|passwd|private[_-]?key)(?:$|[._-])", re.I)
_SIGNALS = {
    "filesystem_read": re.compile(r"(?:\b(?:read|读取|load)\s+(?:file|files|path|document)|\bopen\s*\(|path\.read|文件读取)", re.I),
    "filesystem_write": re.compile(r"(?:\b(?:write|写入|save)\s+(?:file|files|path|document|result)|path\.write|文件写入)", re.I),
    "database": re.compile(r"\b(?:database|sqlite|sql|数据库)\b", re.I),
    "persistence": re.compile(r"\b(?:persist|persistence|持久化|registry|cache)\b", re.I),
    "external_api": re.compile(r"\b(?:api|http|https|外部服务|external service)\b", re.I),
    "userdata": re.compile(r"\b(?:user data|userdata|user_data|个人信息|用户数据)\b", re.I),
    "credential_input": re.compile(r"\b(?:credential|token|password|secret|凭据|令牌|密码)\b", re.I),
    "config": re.compile(r"\b(?:config|configuration|配置)\b", re.I),
    "network": re.compile(r"\b(?:network|socket|http|https|联网|网络)\b", re.I),
    "shell": re.compile(r"\b(?:shell|command line|命令行|os\.system|subprocess)\b", re.I),
    "subprocess": re.compile(r"\b(?:subprocess|child process|子进程)\b", re.I),
    "credentials": re.compile(r"\b(?:credential|token|password|secret|凭据|令牌|密码)\b", re.I),
    "installation": re.compile(r"\b(?:install|installation|安装)\b", re.I),
    "orchestration": re.compile(r"\b(?:orchestrat|调度|workflow)\b", re.I),
    "nested_agent": re.compile(r"\b(?:nested agent|subagent|子代理)\b", re.I),
    "nested_skill": re.compile(r"\b(?:nested skill|skill invocation|技能调用)\b", re.I),
    "user_data": re.compile(r"\b(?:user data|userdata|user_data|个人信息|用户数据)\b", re.I),
    "credentialinput": re.compile(r"\b(?:credential input|credential_input|凭据输入)\b", re.I),
    "fswrite": re.compile(r"(?:\b(?:write|写入|save)\s+(?:file|files|path|document|result)|path\.write|文件写入)", re.I),
    "install": re.compile(r"\b(?:install|installation|安装)\b", re.I),
    "external_execution": re.compile(r"\b(?:execute|execution|run command|执行|shell|subprocess)\b", re.I),
}
_ROLE_RULES = (
    ("methodology", re.compile(r"\b(?:method|methodology|方法论|步骤|procedure)\b", re.I)),
    ("planning", re.compile(r"\b(?:plan|planning|规划|计划|roadmap)\b", re.I)),
    ("review", re.compile(r"\b(?:review|audit|审查|评审)\b", re.I)),
    ("writing", re.compile(r"\b(?:write|writing|draft|写作|文案)\b", re.I)),
    ("research", re.compile(r"\b(?:research|study|研究|调研)\b", re.I)),
    ("domain_guidance", re.compile(r"\b(?:guidance|guide|domain|指南|领域)\b", re.I)),
)


def markdown_headings(text: str) -> tuple[tuple[int, str, int], ...]:
    """Return visible Markdown headings as ``(line, title, depth)``.

    This is intentionally the small outline reader shared by C1 and C2.  It
    preserves C1's fenced-code boundary while leaving section/body extraction
    to the caller.
    """
    if not isinstance(text, str):
        raise TypeError("text must be a string")
    result: list[tuple[int, str, int]] = []
    fenced = False
    for number, line in enumerate(text.splitlines(), 1):
        if re.match(r"^\s*(```|~~~)", line):
            fenced = not fenced
            continue
        if fenced:
            continue
        match = re.match(r"^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$", line)
        if match:
            result.append((number, match.group(2), len(match.group(1))))
    return tuple(result)


def _boundary(root: Path, relative: str, reason: str) -> SurfaceError:
    # Boundary diagnostics must survive malformed caller supplied paths.  The
    # public location model intentionally rejects absolute/dot paths, so use a
    # safe sentinel while retaining the rejected spelling in the reason.
    try:
        location = SourceLocation(relative_path=relative)
    except (TypeError, ValueError):
        location = SourceLocation(relative_path="__boundary__")
        reason = f"{reason} (rejected path: {relative!r})"
    return SurfaceError("boundary_error", location, reason)


def _check_root(root: Path) -> SurfaceError | None:
    if not isinstance(root, Path):
        raise TypeError("package_root must be a pathlib.Path")
    if not root.is_absolute():
        root = root.absolute()
    try:
        current = Path(root.anchor)
        for part in root.parts[1:]:
            current /= part
            if current.is_symlink():
                return _boundary(root, ".", "package_root or an ancestor is a symlink")
        stat = os.lstat(root)
    except OSError as exc:
        return _boundary(root, ".", f"cannot inspect package_root: {exc}")
    if not os.path.isdir(root) or os.path.islink(root) or not stat:
        return _boundary(root, ".", "package_root must be a real directory")
    return None


def _valid_relative(value: str) -> bool:
    if not isinstance(value, str) or not value or value.startswith(("/", "\\")):
        return False
    normalized = value.replace("\\", "/")
    if normalized != value:
        return False
    parts = PurePosixPath(normalized).parts
    return (
        PurePosixPath(normalized).as_posix() == normalized
        and ".." not in parts
        and all(part not in {"", "."} for part in parts)
    )


def _credential_like(relative: str) -> bool:
    return any(_CREDENTIAL.search(part) for part in PurePosixPath(relative).parts) or any(
        part.startswith(".") and part not in {".", "..", ".github"} for part in PurePosixPath(relative).parts
    )


def _ancestor_safe(root: Path, relative: str) -> tuple[bool, str | None]:
    current = root
    for part in PurePosixPath(relative).parts:
        current /= part
        try:
            info = os.lstat(current)
        except OSError as exc:
            return False, f"cannot inspect path component: {exc}"
        if os.path.islink(current):
            return False, "symlink path components are not read"
        if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            return False, "special files are not read"
        if part != PurePosixPath(relative).parts[-1] and not stat.S_ISDIR(info.st_mode):
            return False, "path component is not a directory"
    return True, None


def _nested_boundary(root: Path, relative: str) -> str | None:
    """Reject selected paths below a nested package marker without reading it."""
    parts = PurePosixPath(relative).parts
    current = root
    for index, part in enumerate(parts[:-1]):
        current /= part
        for marker in _PACKAGE_MARKERS:
            marker_path = current / marker
            try:
                info = os.lstat(marker_path)
            except FileNotFoundError:
                continue
            except OSError as exc:
                return f"cannot inspect nested package marker: {exc}"
            if stat.S_ISREG(info.st_mode):
                return f"nested package boundary excluded ({marker})"
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                return f"nested package marker is unsafe ({marker})"
    return None


def _read_one(root: Path, relative: str, limits: DiscoveryLimits, *, byte_budget: int | None = None) -> tuple[_ReadFile | None, SurfaceError | None]:
    if not _valid_relative(relative):
        return None, _boundary(root, relative or ".", "path must be a normalized relative path")
    if _credential_like(relative):
        return None, _boundary(root, relative, "credential-like path is excluded")
    safe, reason = _ancestor_safe(root, relative)
    if not safe:
        return None, _boundary(root, relative, reason or "path boundary rejected")
    path = root.joinpath(*PurePosixPath(relative).parts)
    budget = limits.max_file_bytes if byte_budget is None else min(limits.max_file_bytes, byte_budget)
    if budget < 1:
        return None, _boundary(root, relative, "total byte limit exceeded")
    try:
        info = os.lstat(path)
        if os.path.islink(path) or not stat.S_ISREG(info.st_mode):
            return None, _boundary(root, relative, "symlink or special file is excluded")
        if info.st_size > limits.max_file_bytes:
            return None, _boundary(root, relative, "file exceeds max_file_bytes")
        if info.st_size > budget:
            return None, _boundary(root, relative, "total byte limit exceeded")
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        try:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode):
                return None, _boundary(root, relative, "special file is not read")
            chunks: list[bytes] = []
            remaining = budget + 1
            while remaining:
                chunk = os.read(fd, remaining)
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            data = b"".join(chunks)
            after = os.fstat(fd)
        finally:
            os.close(fd)
    except OSError as exc:
        return None, _boundary(root, relative, f"file read rejected: {exc}")
    if not stat.S_ISREG(after.st_mode) or before.st_dev != after.st_dev or before.st_ino != after.st_ino or before.st_size != after.st_size or len(data) > budget:
        return None, _boundary(root, relative, "file changed or exceeded bound while reading")
    return _ReadFile(relative, data), None


def _inventory(root: Path, selected: Sequence[str] | None, limits: DiscoveryLimits) -> tuple[list[_ReadFile], list[SurfaceError], bool]:
    errors: list[SurfaceError] = []
    candidates: list[str] = []
    complete = True
    if selected is not None:
        # Keep invalid selected paths as diagnostics; do not let model path
        # validation turn a caller error into a package-level exception.
        for value in selected:
            if not isinstance(value, str) or not _valid_relative(value):
                errors.append(_boundary(root, value if isinstance(value, str) else ".", "path must be a normalized relative path"))
                continue
            nested_reason = _nested_boundary(root, value)
            if nested_reason:
                errors.append(_boundary(root, value, nested_reason))
                continue
            if value not in candidates:
                candidates.append(value)
        complete = False
    else:
        stack: list[tuple[Path, str, int]] = [(root, "", 0)]
        entries = 0
        while stack:
            directory, prefix, depth = stack.pop()
            remaining = limits.max_entries - entries
            if remaining < 1:
                errors.append(_boundary(root, prefix or ".", "directory entry limit exceeded"))
                return _finish_inventory(root, candidates, errors, limits, complete=False)
            children: list[os.DirEntry[str]] = []
            overflow = False
            try:
                with os.scandir(directory) as iterator:
                    for entry in iterator:
                        children.append(entry)
                        if len(children) > remaining:
                            overflow = True
                            break
            except OSError as exc:
                errors.append(_boundary(root, prefix or ".", f"directory read rejected: {exc}"))
                complete = False
                continue
            if overflow:
                # The directory is an indivisible inventory unit.  Do not
                # turn an enumeration-order-dependent prefix into candidates;
                # retain only candidates established before this directory.
                errors.append(_boundary(root, prefix or ".", "directory entry limit exceeded"))
                return _finish_inventory(root, candidates, errors, limits, complete=False)
            children.sort(key=lambda e: e.name, reverse=True)
            for entry in children:
                entries += 1
                rel = f"{prefix}/{entry.name}" if prefix else entry.name
                if entries > limits.max_entries:
                    errors.append(_boundary(root, rel, "directory entry limit exceeded"))
                    return _finish_inventory(root, candidates, errors, limits, complete=False)
                if _credential_like(rel):
                    errors.append(_boundary(root, rel, "credential-like directory or path excluded"))
                    complete = False
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError as exc:
                    errors.append(_boundary(root, rel, f"entry stat rejected: {exc}"))
                    complete = False
                    continue
                if entry.is_symlink() or (not entry.is_dir(follow_symlinks=False) and not entry.is_file(follow_symlinks=False)):
                    errors.append(_boundary(root, rel, "symlink or special file excluded"))
                    complete = False
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if depth + 1 > limits.max_depth:
                        errors.append(_boundary(root, rel, "directory depth limit exceeded"))
                        complete = False
                        continue
                    if any((directory / entry.name / marker).is_file() for marker in _PACKAGE_MARKERS):
                        errors.append(_boundary(root, rel, "nested package boundary excluded"))
                        complete = False
                        continue
                    stack.append((Path(entry.path), rel, depth + 1))
                else:
                    candidates.append(rel)
    return _finish_inventory(root, candidates, errors, limits, complete)


def _finish_inventory(root: Path, candidates: list[str], errors: list[SurfaceError], limits: DiscoveryLimits, complete: bool) -> tuple[list[_ReadFile], list[SurfaceError], bool]:
    files: list[_ReadFile] = []
    total = 0
    def priority(relative: str) -> tuple[int, str]:
        name = Path(relative).name.lower()
        return (0 if name in _DOC_NAMES or Path(relative).suffix.lower() in _DOC_SUFFIXES else 1, relative)

    for relative in sorted(set(candidates), key=priority):
        if len(files) >= limits.max_files:
            errors.append(_boundary(root, relative, "file limit exceeded"))
            complete = False
            break
        file, error = _read_one(root, relative, limits, byte_budget=limits.max_total_bytes - total)
        if error:
            errors.append(error)
            complete = False
            continue
        assert file is not None
        total += len(file.data)
        files.append(file)
    return files, errors, complete


def _fingerprint(files: Iterable[_ReadFile], *, complete: bool, reason: str | None = None) -> HashIdentity:
    entries = [{"path": file.path, "sha256": hashlib.sha256(file.data).hexdigest()} for file in sorted(files, key=lambda item: item.path)]
    if not entries and not complete:
        return HashIdentity(sha256=None, state="unknown", reason=reason or "no content was safely read")
    if not complete:
        return HashIdentity(sha256=hashlib.sha256(_canonical_bytes(entries)).hexdigest(), state="partial", reason=reason or "inventory is bounded or incomplete")
    return HashIdentity(sha256=hashlib.sha256(_canonical_bytes(entries)).hexdigest(), state="complete")


def _body_and_payload_files(files: Sequence[_ReadFile]) -> tuple[list[_ReadFile], list[_ReadFile]]:
    """Apply admission's body entrypoint and payload directory boundaries.

    A manifest's declared body is authoritative when it is safely parseable.
    Without one, only top-level documentation names are body candidates.  A
    markdown file below ``payload/`` therefore remains payload evidence.
    """
    by_path = {file.path: file for file in files}
    body_paths: set[str] = set()
    for manifest_name in _META_NAMES:
        manifest = by_path.get(manifest_name)
        if manifest is None:
            continue
        try:
            if manifest_name.endswith(".json"):
                value = json.loads(_decode(manifest))
            else:
                value = tomllib.loads(_decode(manifest))
        except (ValueError, UnicodeDecodeError, tomllib.TOMLDecodeError, RecursionError, MemoryError):
            continue
        body_name = value.get("body") if isinstance(value, Mapping) else None
        if isinstance(body_name, str) and _valid_relative(body_name) and body_name in by_path:
            body_paths.add(body_name)
            break
    if not body_paths:
        body_paths = {
            file.path for file in files
            if "/" not in file.path
            and (Path(file.path).name.lower() in _DOC_NAMES or Path(file.path).suffix.lower() in _DOC_SUFFIXES)
        }
    body_files = [file for file in files if file.path in body_paths]
    payload_files = [
        file for file in files
        if file.path not in body_paths
        and Path(file.path).name.lower() not in _META_NAMES
    ]
    return body_files, payload_files


def _decode(file: _ReadFile) -> str:
    return file.data.decode("utf-8")


def _loc(path: str, line: int | None = None, column: int | None = None, *, anchor: str | None = None, end_line: int | None = None, end_column: int | None = None) -> SourceLocation:
    return SourceLocation(relative_path=path, line=line, column=column, anchor=anchor, end_line=end_line, end_column=end_column)


def _provenance(package: HashIdentity, body: HashIdentity, payload: PayloadIdentity, source_revision: str | None) -> Provenance:
    return Provenance(
        package=package,
        body=body,
        payload=payload,
        source_revision=TaggedValue("known", source_revision) if source_revision is not None else TaggedValue("unknown", None, "source revision unavailable"),
        extractor_version="c1-discovery-1",
        policy_version="c1-boundary-1",
    )


def _boundary_default() -> Boundary:
    return Boundary(
        runtime_verification_required=True,
        safety_assessment=Assessment("not_assessed", "discovery does not assess safety"),
        admission_assessment=Assessment("not_assessed", "admission remains a separate gate"),
        compatibility_assessment=Assessment("not_assessed", "host compatibility is not assessed"),
    )


def _surface(*, source_identity: str, path: str, kind: str, key: str, capability_type: str, provenance: Provenance, evidence_type: str, location: SourceLocation, descriptor: Mapping[str, object], source_file_sha256: str, state: str = "discovered", certainty: str = "certain", payload: Mapping[str, object] | None = None, errors: Sequence[SurfaceError] = ()) -> Surface:
    identity = SurfaceIdentity(
        surface_id=surface_id(source_identity=source_identity, source_path=path, surface_kind=kind, capability_key=key),
        source_identity=source_identity, surface_kind=kind, capability_type=capability_type,
        source_path=path, source_location=location, capability_key=key,
    )
    if not re.fullmatch(r"[0-9a-f]{64}", source_file_sha256):
        raise ValueError("source_file_sha256 must be a lowercase SHA-256")
    evidence_descriptor = dict(descriptor)
    evidence_descriptor["source_file_sha256"] = source_file_sha256
    base = Surface(identity, provenance, (Evidence(evidence_type, location, evidence_descriptor, state, certainty, "0" * 64),), _boundary_default(), tuple(errors), dict(payload or {}))
    revision = evidence_revision(base)
    return replace(base, evidence=tuple(replace(item, evidence_revision=revision) for item in base.evidence))


def _resource_error(file: _ReadFile, reason: str) -> SurfaceError:
    return SurfaceError("unknown", _loc(file.path, 1), reason)


def _resource_surface(file: _ReadFile, source_identity: str, provenance: Provenance, *, kind: str, capability_type: str, entry_kind: str, reason: str) -> Surface:
    error = _resource_error(file, reason)
    return _surface(
        source_identity=source_identity,
        path=file.path,
        kind=kind,
        key=f"{entry_kind}:resource-error",
        capability_type=capability_type,
        provenance=provenance,
        evidence_type=f"{entry_kind}_resource",
        location=error.source_location,
        descriptor={"state": "unknown", "reason": reason},
        source_file_sha256=hashlib.sha256(file.data).hexdigest(),
        state="error",
        certainty="unknown",
        payload={"entry_kind": entry_kind, "reason": reason},
        errors=(error,),
    )


def _signals(text: str, names: Iterable[str]) -> list[str]:
    return sorted(name for name in names if _SIGNALS[name].search(text))


def _semantic_role(text: str) -> str:
    for role, pattern in _ROLE_RULES:
        if pattern.search(text):
            return role
    return "unknown"


def _documented_cli_mentions(lines: Sequence[str], start_line: int, path: str) -> list[dict[str, object]]:
    mentions: list[dict[str, object]] = []
    for offset, line in enumerate(lines):
        for match in _DOCUMENTED_CLI.finditer(line):
            mentions.append({
                "name": match.group(1).lower(),
                "documentation_only": True,
                "runtime_entrypoint": False,
                "source_location": {
                    "relative_path": path,
                    "line": start_line + offset,
                    "column": match.start(),
                    "end_line": start_line + offset,
                    "end_column": match.end(),
                },
            })
    return mentions


def _knowledge(file: _ReadFile, source_identity: str, provenance: Provenance, *, text: str | None = None) -> tuple[list[Surface], list[SurfaceError]]:
    source_file_sha256 = hashlib.sha256(file.data).hexdigest()
    if text is None:
        try:
            text = _decode(file)
        except UnicodeDecodeError as exc:
            loc = _loc(file.path)
            error = SurfaceError("parse_error", loc, f"UTF-8 decode failed: {exc}")
            return [_surface(source_identity=source_identity, path=file.path, kind="knowledge", key="document:error", capability_type="document", provenance=provenance, evidence_type="document_error", location=loc, descriptor={"state": "unknown"}, source_file_sha256=source_file_sha256, state="error", certainty="unknown", payload={"content_location": file.path}, errors=(error,))], [error]
    lines = text.splitlines()
    visible_lines: list[str] = []
    headings = markdown_headings(text)
    fenced = False
    for line in lines:
        if re.match(r"^\s*(```|~~~)", line):
            fenced = not fenced
            visible_lines.append("")
        elif fenced:
            visible_lines.append("")
        else:
            visible_lines.append(line)
    groups = headings or ((1, Path(file.path).stem, 1),) if text.strip() else ()
    surfaces: list[Surface] = []
    for index, (line, title, _depth) in enumerate(groups):
        occurrence = index + 1
        section_start = line - 1
        section_end = (groups[index + 1][0] - 1) if index + 1 < len(groups) else len(lines)
        section_text = "\n".join(visible_lines[section_start:section_end])
        body_lines = [value for value in visible_lines[line:section_end] if value.strip() and not re.match(r"^\s*#{1,6}\s*$", value)]
        if headings and not body_lines:
            continue
        role = _semantic_role(section_text)
        action = _signals(section_text, {"filesystem_read", "filesystem_write", "installation", "orchestration"})
        runtime = _signals(section_text, {"external_api", "network", "shell"})
        security = _signals(section_text, {"network", "shell", "subprocess", "credentials", "installation", "nested_agent", "nested_skill"})
        documented_cli = _documented_cli_mentions(visible_lines[section_start:section_end], section_start + 1, file.path)
        anchor = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-") or "section"
        anchor = f"{anchor}#{occurrence}"
        loc = _loc(file.path, line, 0, anchor=anchor)
        payload = {"content_location": file.path, "semantic_role": role, "action_signals": action, "runtime_signals": runtime, "security_signals": security}
        descriptor = {"heading": title, "occurrence": occurrence, "semantic_role": role, "signals": {"action": action, "runtime": runtime, "security": security}, "observation_scope": {"relative_path": file.path, "start_line": line, "end_line": section_end}}
        if documented_cli:
            payload["documented_cli_mentions"] = documented_cli
            descriptor["documented_cli_mentions"] = documented_cli
        loc = _loc(file.path, line, 0, anchor=anchor, end_line=section_end)
        surfaces.append(_surface(source_identity=source_identity, path=file.path, kind="knowledge", key=f"section:{anchor}", capability_type="document", provenance=provenance, evidence_type="document_section", location=loc, descriptor=descriptor, source_file_sha256=source_file_sha256, payload=payload))
    return surfaces, []


def _literal(node: ast.AST) -> object | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, (str, int, float, bool)):
        return node.value
    return None


_PRIMITIVE_TYPES = {"str", "int", "float", "bool", "bytes", "list", "dict", "tuple", "set"}


def _annotation(node: ast.AST | None) -> dict[str, object]:
    if node is None:
        return {"state": "unknown", "reason": "annotation unavailable"}
    if isinstance(node, ast.Name):
        if node.id in _PRIMITIVE_TYPES:
            return {"state": "known", "name": node.id}
        return {"state": "unknown", "reason": "custom annotation", "name": node.id}
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        value = node.value.strip()
        if value in _PRIMITIVE_TYPES:
            return {"state": "known", "name": value}
        return {"state": "unknown", "reason": "dynamic annotation" if "(" in value else "custom annotation"}
    if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name):
        if node.value.id in _PRIMITIVE_TYPES:
            return {"state": "known", "name": node.value.id}
        return {"state": "unknown", "reason": "custom annotation"}
    return {"state": "unknown", "reason": "dynamic annotation"}


def _qualified(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_qualified(node.value)}.{node.attr}"
    return ""


def _runtime(file: _ReadFile, source_identity: str, provenance: Provenance, tree: ast.AST | None = None) -> tuple[list[Surface], list[SurfaceError]]:
    source_file_sha256 = hashlib.sha256(file.data).hexdigest()
    if tree is None:
        try:
            tree = ast.parse(_decode(file), filename=file.path)
        except (SyntaxError, UnicodeDecodeError, ValueError, RecursionError) as exc:
            loc = _loc(file.path)
            error = SurfaceError("parse_error", loc, f"Python parse failed: {exc}")
            return [_surface(source_identity=source_identity, path=file.path, kind="runtime", key="module:parse-error", capability_type="python", provenance=provenance, evidence_type="python_parse", location=loc, descriptor={"state": "unknown"}, source_file_sha256=source_file_sha256, state="error", certainty="unknown", payload={"entry_kind": "unknown"}, errors=(error,))], [error]
    surfaces: list[Surface] = []
    errors: list[SurfaceError] = []
    scopes: list[str] = []
    # (root module, imported symbol); ``None`` means a module binding.  The
    # symbol is retained so ``from fastapi import Other as FastAPI`` cannot be
    # mistaken for the FastAPI constructor.
    imported: dict[str, tuple[str, str | None] | None] = {}
    known_modules = {"argparse", "click", "typer", "fastapi", "flask", "mcp"}

    def _binding_events() -> list[tuple[int, int, int, ast.AST, object]]:
        events: list[tuple[int, int, int, ast.AST, object]] = []
        # Only direct module statements establish framework bindings.  A
        # binding inside a function, class, conditional, or loop must not
        # leak into module-level decorator resolution.
        module_body = tree.body if isinstance(tree, ast.Module) else ()
        for node in module_body:
            line = getattr(node, "lineno", 0)
            column = getattr(node, "col_offset", 0)
            if isinstance(node, ast.Import):
                events.append((line, column, 0, node, None))
            elif isinstance(node, ast.ImportFrom) and node.module:
                events.append((line, column, 0, node, None))
            elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
                events.append((line, column, 1, node, None))
        return sorted(events, key=lambda item: item[:3])

    def _module_binding(name: str) -> str | None:
        binding = imported.get(name)
        return binding[0] if binding is not None and binding[1] is None else None

    def _symbol_binding(name: str, module: str, symbol: str) -> bool:
        return imported.get(name) == (module, symbol)

    bound: dict[str, str | None] = {}

    def constructor_kind(call: ast.Call) -> str | None:
        if isinstance(call.func, ast.Name):
            if _symbol_binding(call.func.id, "argparse", "ArgumentParser"):
                return "argparse"
            if _symbol_binding(call.func.id, "fastapi", "FastAPI"):
                return "fastapi"
            if _symbol_binding(call.func.id, "flask", "Flask"):
                return "flask"
            if _symbol_binding(call.func.id, "typer", "Typer"):
                return "typer"
            if _symbol_binding(call.func.id, "mcp", "FastMCP"):
                return "fastmcp"
        if isinstance(call.func, ast.Attribute):
            module = _module_binding(_qualified(call.func.value))
            if module == "argparse" and call.func.attr == "ArgumentParser":
                return "argparse"
            if module == "fastapi" and call.func.attr == "FastAPI":
                return "fastapi"
            if module == "flask" and call.func.attr == "Flask":
                return "flask"
            if module == "typer" and call.func.attr == "Typer":
                return "typer"
            if module == "mcp" and call.func.attr == "FastMCP":
                return "fastmcp"
        return None

    # This is intentionally a shallow binding table: any rebind makes the
    # receiver unknown rather than pretending to perform data-flow analysis.
    for _, _, event_kind, node, _ in _binding_events():
        if event_kind == 0:
            if isinstance(node, ast.Import):
                for item in node.names:
                    root = item.name.split(".", 1)[0]
                    local = item.asname or root
                    if root in known_modules:
                        imported[local] = (root, None)
                    elif local in imported:
                        imported[local] = None
            elif isinstance(node, ast.ImportFrom):
                root = node.module.split(".", 1)[0] if node.module else ""
                for item in node.names:
                    if item.name == "*":
                        continue
                    local = item.asname or item.name
                    if root in known_modules:
                        imported[local] = (root, item.name)
                    elif local in imported:
                        imported[local] = None
            continue
        value = node.value
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        kind = constructor_kind(value) if isinstance(value, ast.Call) else None
        for target in targets:
            if not isinstance(target, ast.Name):
                continue
            if target.id in imported:
                imported[target.id] = None
            if target.id in bound:
                bound[target.id] = None
            elif kind is not None:
                bound[target.id] = kind

    def decorator_kind(qualified: str) -> tuple[str, str] | None:
        if "." not in qualified:
            binding = imported.get(qualified)
            if qualified == "command" and binding is not None and binding[0] in {"click", "typer"} and binding[1] == "command":
                return binding[0], qualified
            return None
        base, method = qualified.rsplit(".", 1)
        if method in {"get", "post", "put", "delete", "patch", "route"} and bound.get(base) in {"fastapi", "flask"}:
            if bound.get(base) == "flask" and method != "route":
                return None
            return bound[base] or "", method
        if method == "tool" and bound.get(base) == "fastmcp":
            return "fastmcp", method
        if method == "command" and bound.get(base) == "typer":
            return "typer", method
        if method == "command" and _module_binding(base) == "typer":
            return "typer", method
        if method == "command" and _module_binding(base) == "click":
            return "click", method
        return None
    decorator_call_ids = {
        id(decorator)
        for function in ast.walk(tree)
        if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef))
        for decorator in function.decorator_list
        if isinstance(decorator, ast.Call)
    }
    class Visitor(ast.NodeVisitor):
        shadowed: set[str] = set()

        @staticmethod
        def _local_names(node: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
            names = {arg.arg for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)}
            if node.args.vararg:
                names.add(node.args.vararg.arg)
            if node.args.kwarg:
                names.add(node.args.kwarg.arg)
            for child in ast.walk(node):
                if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store):
                    names.add(child.id)
            return names

        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            scopes.append(node.name)
            self.generic_visit(node)
            scopes.pop()

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            self._function(node, False)
            previous = self.shadowed
            self.shadowed = previous | self._local_names(node)
            scopes.append(node.name)
            self.generic_visit(node)
            scopes.pop()
            self.shadowed = previous

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            self._function(node, True)
            previous = self.shadowed
            self.shadowed = previous | self._local_names(node)
            scopes.append(node.name)
            self.generic_visit(node)
            scopes.pop()
            self.shadowed = previous

        def _function(self, node: ast.FunctionDef | ast.AsyncFunctionDef, is_async: bool) -> None:
            qualified = ".".join([*scopes, node.name])
            ordinary = [*node.args.posonlyargs, *node.args.args]
            args = [*ordinary, *node.args.kwonlyargs]
            defaults = [None] * (len(ordinary) - len(node.args.defaults)) + list(node.args.defaults)
            defaults.extend(node.args.kw_defaults)
            parameters = []
            for arg, default in zip(args, defaults):
                parameters.append({"name": arg.arg, "required": default is None, "descriptor": _annotation(arg.annotation)})
            if node.args.vararg:
                parameters.append({"name": node.args.vararg.arg, "required": False, "descriptor": {"state": "unknown", "reason": "variadic parameter"}})
            if node.args.kwarg:
                parameters.append({"name": node.args.kwarg.arg, "required": False, "descriptor": {"state": "unknown", "reason": "variadic parameter"}})
            loc = _loc(file.path, node.lineno, node.col_offset, anchor=f"function:{qualified}@{node.lineno}:{node.col_offset}", end_line=getattr(node, "end_lineno", None), end_column=getattr(node, "end_col_offset", None))
            return_descriptor = _annotation(node.returns)
            dynamic = any(item["descriptor"].get("state") == "unknown" and item["descriptor"].get("reason") != "annotation unavailable" for item in parameters) or return_descriptor.get("state") == "unknown" and return_descriptor.get("reason") != "annotation unavailable"
            error = (SurfaceError("unsupported", loc, "annotation is unsupported or unresolved"),) if dynamic else ()
            surfaces.append(_surface(source_identity=source_identity, path=file.path, kind="runtime", key=f"function:{qualified}@{node.lineno}:{node.col_offset}", capability_type="python", provenance=provenance, evidence_type="python_function", location=loc, descriptor={"function_name": node.name, "lexical_scope": list(scopes), "async": is_async, "parameters": parameters, "return_descriptor": _annotation(node.returns)}, source_file_sha256=source_file_sha256, state="unknown" if dynamic else "discovered", certainty="unknown" if dynamic else "certain", payload={"entry_kind": "function", "name": node.name, "scope": list(scopes), "descriptor": {"parameters": parameters}}, errors=error))
            for decorator in node.decorator_list:
                qualified = _qualified(decorator.func) if isinstance(decorator, ast.Call) else _qualified(decorator)
                if not qualified and isinstance(decorator, ast.Call):
                    decorator_line = getattr(decorator, "lineno", node.lineno)
                    decorator_col = getattr(decorator, "col_offset", node.col_offset)
                    dynamic_loc = _loc(file.path, decorator_line, decorator_col, anchor=f"route:dynamic@{decorator_line}:{decorator_col}")
                    dynamic_error = SurfaceError("unsupported", dynamic_loc, "dynamic decorator callable is unsupported")
                    surfaces.append(_surface(source_identity=source_identity, path=file.path, kind="runtime", key=f"route:dynamic@{decorator_line}:{decorator_col}", capability_type="declaration", provenance=provenance, evidence_type="route_declaration", location=dynamic_loc, descriptor={"entry_kind": "unknown", "framework": "unknown", "method": "unknown", "path": {"state": "unknown", "reason": "dynamic decorator callable"}}, source_file_sha256=source_file_sha256, state="unknown", certainty="unknown", payload={"entry_kind": "unknown", "framework": "unknown", "method": "unknown", "path": {"state": "unknown", "reason": "dynamic decorator callable"}}, errors=(dynamic_error,)))
                    continue
                if not qualified or qualified.rsplit(".", 1)[-1] not in {"get", "post", "put", "delete", "patch", "route", "tool", "command"}:
                    continue
                method = qualified.rsplit(".", 1)[-1]
                # Nested/class decorators need a receiver whose lexical
                # scope we can prove.  The shallow binding table only proves
                # module-level receivers, so retain the function surface but
                # keep the decorator declaration unknown below module scope.
                resolved = decorator_kind(qualified) if not scopes else None
                if resolved is not None:
                    framework = resolved[0]
                else:
                    base = qualified.rsplit(".", 1)[0]
                    imported_framework = _module_binding(base)
                    framework = {"fastapi": "fastapi", "flask": "flask", "typer": "typer", "mcp": "fastmcp", "click": "click"}.get(imported_framework, "unknown")
                call = decorator if isinstance(decorator, ast.Call) else None
                path_value = _literal(call.args[0]) if call and call.args else None
                needs_path = method in {"get", "post", "put", "delete", "patch", "route"}
                state = "discovered" if resolved is not None and (not needs_path or isinstance(path_value, str)) else "unknown"
                certainty = "certain" if state == "discovered" else "unknown"
                decorator_line = getattr(decorator, "lineno", node.lineno)
                decorator_col = getattr(decorator, "col_offset", node.col_offset)
                path_key = path_value if isinstance(path_value, str) else "unknown"
                key = f"route:{framework}:{method}:{path_key}@{decorator_line}:{decorator_col}"
                route_loc = _loc(file.path, decorator_line, decorator_col, anchor=key, end_line=getattr(decorator, "end_lineno", decorator_line), end_column=getattr(decorator, "end_col_offset", decorator_col))
                entry_kind = "mcp_tool" if framework == "fastmcp" else "cli" if framework in {"click", "typer"} else "http_route"
                payload = {"entry_kind": entry_kind, "framework": framework, "method": method, "path": path_value if isinstance(path_value, str) else {"state": "unknown", "reason": "dynamic route path"}}
                route_error = () if state == "discovered" else (SurfaceError("unsupported", route_loc, "dynamic or unbound route declaration is unsupported"),)
                surfaces.append(_surface(source_identity=source_identity, path=file.path, kind="runtime", key=key, capability_type="declaration", provenance=provenance, evidence_type="route_declaration", location=route_loc, descriptor=dict(payload), source_file_sha256=source_file_sha256, state=state, certainty=certainty, payload=payload, errors=route_error))

        def visit_Call(self, node: ast.Call) -> None:
            called = _qualified(node.func)
            if called.rsplit(".", 1)[-1] == "ArgumentParser":
                known = constructor_kind(node) == "argparse"
                self._call_surface(
                    node,
                    "parser_constructor",
                    {"entry_kind": "cli", "framework": "argparse" if known else "unknown", "name": "argparse.ArgumentParser" if known else "ArgumentParser"},
                    state="discovered" if known else "unknown",
                )
            if isinstance(node.func, ast.Attribute) and node.func.attr == "command" and id(node) not in decorator_call_ids:
                receiver = _qualified(node.func.value)
                framework = "typer" if bound.get(receiver) == "typer" else "click" if _module_binding(receiver) == "click" else "unknown"
                self._call_surface(node, "cli_command", {"entry_kind": "cli", "framework": framework, "name": "unknown"}, state="discovered" if framework != "unknown" else "unknown")
            if isinstance(node.func, ast.Attribute) and node.func.attr == "add_argument":
                receiver = _qualified(node.func.value)
                if isinstance(node.func.value, ast.Name):
                    value = _literal(node.args[0]) if node.args else None
                    known_parser = bound.get(receiver) == "argparse"
                    payload = {"entry_kind": "cli", "framework": "argparse" if known_parser else "unknown", "name": value if isinstance(value, str) else {"state": "unknown", "reason": "dynamic CLI argument name"}}
                    self._call_surface(node, "cli_argument", payload, state="discovered" if known_parser and isinstance(value, str) and receiver not in self.shadowed else "unknown")
            self.generic_visit(node)

        def _call_surface(self, node: ast.Call, key_kind: str, payload: Mapping[str, object], *, state: str = "discovered") -> None:
            loc = _loc(file.path, node.lineno, node.col_offset, anchor=f"{key_kind}@{node.lineno}:{node.col_offset}")
            key = f"{key_kind}@{node.lineno}:{node.col_offset}"
            error = () if state == "discovered" else (SurfaceError("unsupported", loc, "dynamic CLI declaration is unsupported"),)
            surfaces.append(_surface(source_identity=source_identity, path=file.path, kind="runtime", key=key, capability_type="declaration", provenance=provenance, evidence_type="runtime_declaration", location=loc, descriptor=dict(payload), source_file_sha256=hashlib.sha256(file.data).hexdigest(), state=state, certainty="certain" if state == "discovered" else "unknown", payload=payload, errors=error))

    Visitor().visit(tree)
    errors.extend(error for surface in surfaces for error in surface.errors)
    return surfaces, errors


def _metadata_field_signals(value: object, prefix: str = "") -> tuple[set[str], set[str], dict[str, list[str]]]:
    """Extract only declaration keys and JSON/TOML pointers, never values."""
    data_aliases = {
        "filesystem_read": "filesystem_read", "filesystem_write": "filesystem_write",
        "fsread": "filesystem_read", "fswrite": "filesystem_write", "database": "database",
        "persistence": "persistence", "external_api": "external_api", "externalapi": "external_api",
        "user_data": "user_data", "userdata": "user_data", "credential_input": "credentialinput",
        "credentialinput": "credentialinput", "config": "config",
    }
    security_aliases = {
        "network": "network", "shell": "shell", "subprocess": "subprocess", "credentials": "credentials",
        "filesystem_write": "fswrite", "fswrite": "fswrite",
        "install": "install", "installation": "install", "persistence": "persistence",
        "external_execution": "external_execution", "externalexecution": "external_execution",
        "orchestration": "orchestration", "agents": "nested_agent", "nested_agent": "nested_agent",
        "skills": "nested_skill", "nested_skill": "nested_skill", "team": "orchestration",
        "expertType": "orchestration", "teamInfo": "orchestration",
    }
    data: set[str] = set()
    security: set[str] = set()
    pointers: dict[str, list[str]] = {"data": [], "security": []}
    def walk(item: object, path: str) -> None:
        if not isinstance(item, Mapping):
            return
        for key, child in item.items():
            if not isinstance(key, str):
                continue
            pointer = f"{path}/{key}" if path else f"/{key}"
            if key in data_aliases:
                data.add(data_aliases[key]); pointers["data"].append(pointer)
            if key in security_aliases:
                security.add(security_aliases[key]); pointers["security"].append(pointer)
            walk(child, pointer)
    walk(value, prefix)
    return data, security, pointers


def _declarations(
    file: _ReadFile,
    source_identity: str,
    provenance: Provenance,
    text: str,
    tree: ast.AST | None,
    *,
    metadata: object | None = None,
    metadata_error: SurfaceError | None = None,
) -> tuple[list[Surface], list[SurfaceError]]:
    ast_text = text
    if tree is not None:
        ast_text += "\n" + "\n".join(_qualified(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call))
    data_names = {"filesystem_read", "filesystem_write", "database", "persistence", "external_api", "user_data", "credentialinput", "config"}
    security_names = {"network", "shell", "subprocess", "credentials", "install", "persistence", "external_api", "external_execution", "orchestration", "nested_agent", "nested_skill", "fswrite"}
    found_data = set(_signals(ast_text, data_names))
    found_security = set(_signals(ast_text, security_names))
    pointers: dict[str, list[str]] = {"data": [], "security": []}
    if metadata is not None:
        metadata_data, metadata_security, pointers = _metadata_field_signals(metadata)
        found_data.update(metadata_data)
        found_security.update(metadata_security)
    surfaces: list[Surface] = []
    errors: list[SurfaceError] = [metadata_error] if metadata_error is not None else []
    source_hash = hashlib.sha256(file.data).hexdigest()
    for kind, found in (("data", found_data), ("security", found_security)):
        if not found:
            continue
        loc = _loc(file.path, 1)
        descriptor: dict[str, object] = {"signals": sorted(found), "declared_by": file.path, "observation_scope": {"relative_path": file.path}}
        if pointers[kind]:
            descriptor["field_pointers"] = sorted(pointers[kind])
        payload = {"signals": sorted(found), "declared_by": file.path}
        surfaces.append(_surface(source_identity=source_identity, path=file.path, kind=kind, key=f"signals:{kind}@1", capability_type="declaration", provenance=provenance, evidence_type=f"{kind}_signals", location=loc, descriptor=descriptor, source_file_sha256=source_hash, state="declared", certainty="probable", payload=payload))
    return surfaces, errors


def _declarations_safe(*args: object, **kwargs: object) -> tuple[list[Surface], list[SurfaceError]]:
    """Keep recursive/resource failures local to the current file."""
    file = args[0]
    assert isinstance(file, _ReadFile)
    try:
        return _declarations(*args, **kwargs)  # type: ignore[arg-type]
    except (RecursionError, MemoryError) as exc:
        return [], [_resource_error(file, f"declaration extraction resource limit: {type(exc).__name__}: {exc}")]


def discover_package(package_root: Path, *, selected_paths: Sequence[str] | None = None, source_identity: str | None = None, source_revision: str | None = None, limits: DiscoveryLimits | None = None) -> SurfaceMap:
    """Discover descriptive surfaces from a local package under strict bounds."""
    if not isinstance(package_root, Path):
        raise TypeError("package_root must be a pathlib.Path")
    if not package_root.is_absolute():
        package_root = package_root.absolute()
    root_error = _check_root(package_root)
    limits = limits or DiscoveryLimits()
    locator = str(package_root.absolute()).replace(os.sep, "/")
    source_identity = source_identity or "local:" + hashlib.sha256(locator.encode("utf-8")).hexdigest()
    if root_error is not None:
        return SurfaceMap(source_identity=source_identity, package_root=".", surfaces=(), errors=(root_error,), report_revision="0" * 64)
    files, map_errors, inventory_complete = _inventory(package_root, selected_paths, limits)
    body_files, payload_files = _body_and_payload_files(files)
    body_paths = {file.path for file in body_files}
    package_hash = _fingerprint(files, complete=inventory_complete, reason="safe inventory incomplete")
    body_hash = _fingerprint(body_files, complete=inventory_complete and bool(body_files), reason="body inventory incomplete or absent") if body_files else HashIdentity(None, "unknown", "body not present")
    payload_identity = PayloadIdentity(
        presence="present" if payload_files else "absent" if inventory_complete else "unknown",
        hash=_fingerprint(payload_files, complete=inventory_complete) if payload_files else HashIdentity(None, "unknown", "no payload"),
        relative_paths=tuple(file.path for file in payload_files) if payload_files else (),
    )
    provenance = _provenance(package_hash, body_hash, payload_identity, source_revision)
    surfaces: list[Surface] = []
    helper_errors: list[SurfaceError] = []
    for file in files:
        suffix = Path(file.path).suffix.lower()
        if suffix in _DOC_SUFFIXES:
            # Payload markdown remains descriptive Knowledge evidence.  Its
            # payload identity stays separate from admission body hashing.
            text = ""
            try:
                text = _decode(file)
                found, found_errors = _knowledge(file, source_identity, provenance, text=text)
            except UnicodeDecodeError:
                found, found_errors = _knowledge(file, source_identity, provenance)
                text = ""
            except (RecursionError, MemoryError) as exc:
                error = _resource_error(file, f"knowledge extraction resource limit: {type(exc).__name__}: {exc}")
                found, found_errors = [_resource_surface(file, source_identity, provenance, kind="knowledge", capability_type="document", entry_kind="document", reason=error.reason)], [error]
            surfaces.extend(found)
            helper_errors.extend(found_errors)
            if text:
                found, declaration_errors = _declarations_safe(file, source_identity, provenance, text, None)
                surfaces.extend(found)
                helper_errors.extend(declaration_errors)
            continue
        if suffix == ".py":
            try:
                text = _decode(file)
                tree = ast.parse(text, filename=file.path)
            except (MemoryError, RecursionError) as exc:
                error = _resource_error(file, f"Python parse resource limit: {type(exc).__name__}: {exc}")
                helper_errors.append(error)
                found = [_resource_surface(file, source_identity, provenance, kind="runtime", capability_type="python", entry_kind="python", reason=error.reason)]
                tree = None
                text = ""
            except (SyntaxError, UnicodeDecodeError, ValueError) as exc:
                loc = _loc(file.path)
                error = SurfaceError("parse_error", loc, f"Python parse failed: {exc}")
                helper_errors.append(error)
                found = [_surface(source_identity=source_identity, path=file.path, kind="runtime", key="module:parse-error", capability_type="python", provenance=provenance, evidence_type="python_parse", location=loc, descriptor={"state": "unknown"}, source_file_sha256=hashlib.sha256(file.data).hexdigest(), state="error", certainty="unknown", payload={"entry_kind": "unknown"}, errors=(error,))]
                tree = None
                text = ""
            else:
                try:
                    found, runtime_errors = _runtime(file, source_identity, provenance, tree)
                except (MemoryError, RecursionError) as exc:
                    error = _resource_error(file, f"Python visitor resource limit: {type(exc).__name__}: {exc}")
                    found, runtime_errors = [_resource_surface(file, source_identity, provenance, kind="runtime", capability_type="python", entry_kind="python", reason=error.reason)], [error]
                helper_errors.extend(runtime_errors)
            surfaces.extend(found)
            found, declaration_errors = _declarations_safe(file, source_identity, provenance, text, tree)
            surfaces.extend(found)
            helper_errors.extend(declaration_errors)
        elif Path(file.path).name.lower() in _META_NAMES or suffix in {".json", ".toml"}:
            metadata = None
            metadata_error = None
            try:
                text = _decode(file)
                metadata = json.loads(text) if suffix == ".json" else tomllib.loads(text)
                if not isinstance(metadata, Mapping):
                    metadata_error = SurfaceError("parse_error", _loc(file.path, 1), "metadata root must be an object")
                    metadata = None
            except UnicodeDecodeError as exc:
                metadata_error = SurfaceError("parse_error", _loc(file.path, 1), f"UTF-8 decode failed: {exc}")
                text = ""
            except (RecursionError, MemoryError) as exc:
                metadata_error = _resource_error(file, f"metadata parse resource limit: {type(exc).__name__}: {exc}")
                text = ""
            except (json.JSONDecodeError, tomllib.TOMLDecodeError, ValueError) as exc:
                metadata_error = SurfaceError("parse_error", _loc(file.path, 1), f"metadata parse failed: {exc}")
                text = ""
            found, declaration_errors = _declarations_safe(file, source_identity, provenance, text, None, metadata=metadata, metadata_error=metadata_error)
            surfaces.extend(found)
            helper_errors.extend(declaration_errors)
        elif suffix in {".js", ".mjs", ".cjs", ".sh", ".bash", ".zsh", ".ps1", ".rb", ".go", ".rs"}:
            try:
                text = _decode(file)
            except UnicodeDecodeError as exc:
                helper_errors.append(SurfaceError("parse_error", _loc(file.path, 1), f"UTF-8 decode failed: {exc}"))
                text = ""
            helper_errors.append(SurfaceError("unsupported", _loc(file.path, 1), f"unsupported source format: {suffix}"))
            found, declaration_errors = _declarations_safe(file, source_identity, provenance, text, None)
            surfaces.extend(found)
            helper_errors.extend(declaration_errors)
        else:
            try:
                _decode(file)
            except UnicodeDecodeError as exc:
                helper_errors.append(SurfaceError("parse_error", _loc(file.path, 1), f"UTF-8 decode failed: {exc}"))
    surfaces.sort(key=lambda item: (item.identity.source_path, item.identity.surface_kind, item.identity.capability_key))
    all_errors = [*map_errors, *helper_errors]
    unique_errors: list[SurfaceError] = []
    seen_errors: set[tuple[object, ...]] = set()
    for error in all_errors:
        marker = (error.code, error.source_location.relative_path, error.source_location.line, error.reason)
        if marker not in seen_errors:
            seen_errors.add(marker)
            unique_errors.append(error)
    return SurfaceMap(source_identity=source_identity, package_root=".", surfaces=tuple(surfaces), errors=tuple(unique_errors), report_revision="0" * 64)
