from __future__ import annotations

import json
import hashlib
import os
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class ImportReport:
    staged: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    errors: list[dict[str, str]] = field(default_factory=list)


def import_archive(source: Path, root: Path, *, continue_on_error: bool = False,
                   record_provenance: bool = False) -> ImportReport:
    """Convert a public archive into isolated, unreviewed staging assets.

    This function only reads ordinary files and copies them. It never follows
    symlinks, runs scripts, installs dependencies, or writes to ``library``.
    """

    source = source.resolve()
    root = root.resolve()
    if not source.is_dir():
        raise ValueError(f"archive directory does not exist: {source}")

    report = ImportReport()
    for plural, kind in (("experts", "expert"), ("skills", "skill")):
        collection = source / plural
        if continue_on_error and collection.is_symlink():
            report.errors.append({"type": kind, "id": plural, "error_type": "SymlinkedSourceCollection"})
            continue
        if not collection.is_dir():
            continue
        for item in sorted(collection.iterdir(), key=lambda path: path.name):
            if continue_on_error and (item.is_symlink() or any(path.is_symlink() for path in item.rglob("*"))):
                report.errors.append({"type": kind, "id": item.name, "error_type": "SymlinkedSourceAsset"})
                continue
            if not item.is_dir() or item.is_symlink():
                continue
            if kind == "skill" and not _find_skill_body(item):
                report.skipped.append(f"{kind}/{item.name}")
                continue
            if kind == "expert" and not _find_expert_body(item):
                report.skipped.append(f"{kind}/{item.name}")
                continue
            try:
                _stage_asset(item, kind, root, report, record_provenance=record_provenance)
            except (OSError, ValueError) as exc:
                if not continue_on_error:
                    raise
                report.errors.append({"type": kind, "id": item.name,
                                      "error_type": type(exc).__name__})
    report.staged.sort()
    report.skipped.sort()
    return report


def _find_skill_body(source_dir: Path) -> Path | None:
    direct = source_dir / "SKILL.md"
    if direct.is_file() and not direct.is_symlink():
        try:
            wrapper = direct.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return direct  # The staging boundary reports the unreadable member.
        pointer = re.fullmatch(
            r"---\r?\n.*?\r?\n---\s*<!--\s*Main content in SKILLS\.md\s*-->\s*",
            wrapper, flags=re.DOTALL,
        )
        target = source_dir / "SKILLS.md"
        if pointer and target.is_file() and not target.is_symlink():
            return target
        return direct
    return next(
        (path for path in sorted(source_dir.rglob("SKILL.md")) if path.is_file() and not path.is_symlink()),
        None,
    )


def _find_expert_body(source_dir: Path) -> Path | None:
    agent_bodies = sorted((source_dir / "agents").glob("*.md")) if (source_dir / "agents").is_dir() else []
    candidates = [
        source_dir / "PLAYBOOK.md",
        *agent_bodies,
        source_dir / "agent.md",
        source_dir / "README.md",
    ]
    return next((path for path in candidates if path.is_file() and not path.is_symlink()), None)


def _stage_asset(source_dir: Path, kind: str, root: Path, report: ImportReport, *,
                 record_provenance: bool = False) -> None:
    asset_id = _safe_id(source_dir.name)
    plural = "experts" if kind == "expert" else "skills"
    stage_dir = root / "staging" / plural / asset_id
    if stage_dir.exists() or stage_dir.is_symlink():
        raise FileExistsError(f"staging asset already exists: {stage_dir}")
    stage_dir.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix=f"ach-{kind}-", dir=stage_dir.parent) as temp_dir:
        temp_path = Path(temp_dir) / asset_id
        temp_path.mkdir()
        body = _find_expert_body(source_dir) if kind == "expert" else _find_skill_body(source_dir)
        assert body is not None
        body_name = "PLAYBOOK.md" if kind == "expert" else "SKILL.md"
        if record_provenance:
            (temp_path / body_name).write_bytes(body.read_bytes())
        else:
            (temp_path / body_name).write_text(body.read_text(encoding="utf-8"), encoding="utf-8")
        metadata_body = source_dir / "SKILL.md" if kind == "skill" else body
        wrapper_used = (kind == "skill" and metadata_body.is_file() and not metadata_body.is_symlink()
                        and body == source_dir / "SKILLS.md")
        # Keep the metadata wrapper in staging: its conditions still require
        # admission checks even when another local file supplies the body.
        _copy_payload(source_dir, temp_path / "payload", exclude={body})
        description = (_frontmatter_description(body)
                       or (_frontmatter_description(metadata_body) if wrapper_used else "")
                       or _plugin_description(source_dir))
        manifest = _render_manifest(
            asset_id=asset_id,
            kind=kind,
            name=source_dir.name,
            description=description,
            body_name=body_name,
            source_id=f"{plural}/{source_dir.name}",
        )
        if record_provenance:
            entries = [(str(p.relative_to(source_dir)), hashlib.sha256(p.read_bytes()).hexdigest())
                       for p in sorted(source_dir.rglob("*")) if p.is_file() and not p.is_symlink()]
            provenance = {
                "source_body_path": body.relative_to(source_dir).as_posix(),
                "source_body_sha256": hashlib.sha256(body.read_bytes()).hexdigest(),
                "source_package_sha256": hashlib.sha256(json.dumps(entries, separators=(",", ":")).encode()).hexdigest(),
            }
            if wrapper_used:
                provenance["source_metadata_path"] = metadata_body.relative_to(source_dir).as_posix()
                provenance["source_metadata_sha256"] = hashlib.sha256(metadata_body.read_bytes()).hexdigest()
                header = metadata_body.read_text(encoding="utf-8").split("\n---", 1)[0]
                version = re.search(r"(?m)^version:\s*([^\n]+)", header)
                if version:
                    provenance["source_version"] = version.group(1).strip().strip("\"'")
            manifest += "\n[import_provenance]\n" + "\n".join(
                f"{key} = {json.dumps(value)}" for key, value in provenance.items()) + "\n"
        (temp_path / "manifest.toml").write_text(manifest, encoding="utf-8")
        os.replace(temp_path, stage_dir)
    report.staged.append(f"{kind}/{asset_id}")


def _copy_payload(source_dir: Path, destination: Path, exclude: set[Path]) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    for current, dirs, files in os.walk(source_dir, followlinks=False):
        current_path = Path(current)
        dirs[:] = sorted(directory for directory in dirs if not (current_path / directory).is_symlink())
        for filename in sorted(files):
            source_path = current_path / filename
            if source_path in exclude or source_path.is_symlink():
                continue
            relative = source_path.relative_to(source_dir)
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source_path, target)


def _frontmatter_description(path: Path) -> str:
    lines = path.read_text(encoding="utf-8").split("\n")
    if not lines or lines[0].rstrip(" \t") != "---":
        return ""
    end = next((index for index in range(1, len(lines)) if lines[index].rstrip(" \t") == "---"), None)
    if end is None:
        return ""
    for index in range(1, end):
        match = re.fullmatch(r"description:[ \t]*(.*)", lines[index])
        if match is None:
            continue
        value = match.group(1).strip()
        block = re.fullmatch(r"([|>])([+-]?)(?:[ \t]+#.*)?", value)
        if block is None:
            return value.strip('"\'')
        remaining = lines[index + 1:end]
        first = next((line for line in remaining if line.strip()), "")
        indent = len(first) - len(first.lstrip(" "))
        if indent == 0:
            return ""
        content = []
        for line in remaining:
            if line.strip() and len(line) - len(line.lstrip(" ")) < indent:
                break
            content.append(line[indent:] if len(line) >= indent else "")
        return _block_description(content, block.group(1), block.group(2))
    return ""


def _block_description(lines: list[str], style: str, chomp: str) -> str:
    trailing = len(lines)
    while trailing and lines[trailing - 1] == "":
        trailing -= 1
    if trailing == 0:
        return "\n" * len(lines) if chomp == "+" else ""
    content = lines[:trailing]
    if style == "|":
        value = "\n".join(content)
    else:
        parts = []
        for index, line in enumerate(content):
            parts.append(line)
            if index == len(content) - 1:
                continue
            following = content[index + 1]
            if line.startswith((" ", "\t")) or following.startswith((" ", "\t")):
                parts.append("\n")
            elif line == "":
                parts.append("\n")
            elif following == "":
                next_text = next((content[item] for item in range(index + 1, len(content)) if content[item] != ""), "")
                parts.append("\n" if next_text.startswith((" ", "\t")) else "")
            else:
                parts.append(" ")
        value = "".join(parts)
    value += "\n" * (len(lines) - trailing + 1)
    if chomp == "-":
        return value.rstrip("\n")
    if chomp != "+":
        return value.rstrip("\n") + "\n"
    return value


def _plugin_description(source_dir: Path) -> str:
    plugin = source_dir / "plugin.json"
    if not plugin.is_file() or plugin.is_symlink():
        return ""
    try:
        raw = json.loads(plugin.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return ""
    value = raw.get("description", "") if isinstance(raw, dict) else ""
    return value if isinstance(value, str) else ""


def _safe_id(value: str) -> str:
    normalized = re.sub(r"[^a-zA-Z0-9._-]+", "-", value).strip("-.")
    if not normalized:
        raise ValueError(f"cannot derive a safe asset id from {value!r}")
    return normalized.lower()


def _render_manifest(*, asset_id: str, kind: str, name: str, description: str, body_name: str, source_id: str) -> str:
    description_literal = json.dumps(description, ensure_ascii=False).replace("\x7f", "\\u007f")
    lines = [
        f'id = "{_toml_string(asset_id)}"',
        f'type = "{kind}"',
        f'name = "{_toml_string(name)}"',
        f'description = {description_literal}',
        f'body = "{body_name}"',
        'tags = ["workbuddy", "imported"]',
        'source = "workbuddy-public"',
        f'source_id = "{_toml_string(source_id)}"',
        'trust_level = "unreviewed"',
        'version = "imported"',
        '',
        '[permissions]',
        'filesystem_read = "unknown"',
        'filesystem_write = "unknown"',
        'network = "unknown"',
        'shell = "unknown"',
        'subprocess = "unknown"',
        'credentials = "unknown"',
        '',
        '[compatibility]',
        'codex = "unknown"',
        'hermes = "unknown"',
        'generic_mcp = false',
        '',
    ]
    return "\n".join(lines)


def _toml_string(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")
