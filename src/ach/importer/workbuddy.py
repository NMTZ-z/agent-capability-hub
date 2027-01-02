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
            try:
                if kind == "expert" and not _find_expert_body(item):
                    report.skipped.append(f"{kind}/{item.name}")
                    continue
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


def _expert_entry(paths: set[str], read_text) -> str:
    """Select guidance only, never execute plugin/team instructions.

    ACH manifest selection is handled by the caller and takes precedence.
    CodeBuddy metadata supports agentName and teamInfo.leadAgent identifiers,
    with an optional relative agents directory (default: agents).
    """
    declarations = []
    for metadata in (".codebuddy-plugin/plugin.json", "plugin.json"):
        if metadata not in paths:
            continue
        try:
            raw = json.loads(read_text(metadata))
        except (ValueError, TypeError, UnicodeError) as error:
            raise ValueError("invalid Expert plugin metadata") from error
        if not isinstance(raw, dict):
            raise ValueError("Expert plugin metadata must be an object")
        team = raw.get("teamInfo", {})
        if not isinstance(team, dict):
            raise ValueError("invalid Expert teamInfo")
        selectors = [raw[k] for k in ("agentName",) if k in raw]
        if "leadAgent" in team:
            selectors.append(team["leadAgent"])
        if not selectors:
            agents = raw.get("agents")
            if isinstance(agents, list) or (isinstance(agents, str) and agents.endswith(".md")):
                members = agents if isinstance(agents, list) else [agents]
                if len(members) != 1:
                    raise ValueError("ambiguous Expert agents files require a named entry identifier")
                entry = members[0]
                if (not isinstance(entry, str) or "\\" in entry or Path(entry).is_absolute()
                        or ".." in Path(entry).parts or not entry.endswith(".md")):
                    raise ValueError("invalid Expert agents file")
                entry = Path(entry).as_posix()
                if entry not in paths:
                    raise ValueError("declared Expert entry is missing or unsafe")
                declarations.append(entry)
                continue
            if "agents" in raw and (not isinstance(agents, str) or not agents or "\\" in agents
                    or Path(agents).is_absolute() or ".." in Path(agents).parts):
                raise ValueError("invalid Expert agents declaration")
            continue
        if any(not isinstance(v, str) or re.fullmatch(r"[\w-]+", v) is None for v in selectors):
            raise ValueError("invalid Expert entry identifier")
        if len(set(selectors)) != 1:
            raise ValueError("conflicting Expert entry identifiers")
        declared = raw.get("agents", "agents")
        def safe_path(value):
            if (not isinstance(value, str) or not value or "\\" in value
                    or Path(value).is_absolute() or ".." in Path(value).parts):
                raise ValueError("invalid Expert agents path")
            return Path(value).as_posix()
        if isinstance(declared, list):
            members = [safe_path(v) for v in declared]
            matches = [v for v in members if Path(v).name == selectors[0] + ".md"]
            if len(matches) != 1:
                raise ValueError("ambiguous Expert agents declaration")
            entry = matches[0]
        else:
            directory = safe_path(declared)
            entry = directory if directory.endswith(".md") else (Path(directory) / (selectors[0] + ".md")).as_posix()
            if Path(entry).name != selectors[0] + ".md":
                raise ValueError("conflicting Expert agents path")
        if entry not in paths:
            raise ValueError("declared Expert entry is missing or unsafe")
        declarations.append(entry)
    if declarations:
        if len(set(declarations)) != 1:
            raise ValueError("conflicting Expert plugin declarations")
        return declarations[0]
    if "PLAYBOOK.md" in paths:
        return "PLAYBOOK.md"
    agents = sorted(p for p in paths if Path(p).parent.as_posix() == "agents" and p.endswith(".md"))
    if len(agents) > 1:
        raise ValueError("ambiguous Expert agents require an explicit entry")
    return next(iter(agents), next((p for p in ("agent.md", "README.md") if p in paths), ""))


def _find_expert_body(source_dir: Path) -> Path | None:
    # Reject symlinked ancestors as well as the final member.
    if source_dir.is_symlink():
        raise ValueError("symlinked Expert source")
    paths = set()
    for path in source_dir.rglob("*"):
        relative = path.relative_to(source_dir)
        if path.is_symlink() or any((source_dir / parent).is_symlink() for parent in relative.parents):
            raise ValueError("symlinked Expert package member")
        if path.is_file():
            paths.add(relative.as_posix())
    if "manifest.toml" in paths:
        import tomllib
        raw = tomllib.loads((source_dir / "manifest.toml").read_text(encoding="utf-8"))
        entry = raw.get("body")
        if (not isinstance(entry, str) or not entry or "\\" in entry
                or Path(entry).is_absolute() or ".." in Path(entry).parts or entry not in paths):
            raise ValueError("invalid Expert manifest body")
    else:
        entry = _expert_entry(paths, lambda p: (source_dir / p).read_text(encoding="utf-8"))
    return source_dir / entry if entry else None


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
        body_metadata = package_metadata(body.read_text(encoding="utf-8"))
        wrapper_metadata = package_metadata(metadata_body.read_text(encoding="utf-8")) if wrapper_used else {}
        metadata = {**wrapper_metadata, **body_metadata}
        source_metadata_file = body if body_metadata else metadata_body
        frontmatter_purpose = any(metadata.get(k) for k in (
            "description", "description_zh", "description_en", "summary", "profession", "triggers",
            "domains", "functions"))
        if not metadata.get("description"):
            metadata["description"] = _plugin_description(source_dir)
        metadata["purpose_status"] = "declared" if frontmatter_purpose or metadata.get("description") else "unknown"
        metadata["purpose_source"] = (
            "package_frontmatter" if frontmatter_purpose else "package_plugin" if metadata.get("description") else "unknown"
        )
        metadata["provenance_status"] = "recorded" if record_provenance else "unknown"
        manifest = _render_manifest(
            asset_id=asset_id,
            kind=kind,
            name=source_dir.name,
            description=metadata["description"],
            body_name=body_name,
            source_id=f"{plural}/{source_dir.name}",
            catalog_metadata=metadata,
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
                if metadata.get("version"):
                    provenance["source_version"] = metadata["version"]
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
    value = package_metadata(path.read_text(encoding="utf-8")).get("description", "")
    return value if isinstance(value, str) else ""


def package_metadata(source: str) -> dict[str, object]:
    # shortcut: accepts scalar and simple list frontmatter, unsupported YAML stays unknown, add a YAML parser only if source formats require it.
    lines = source.replace("\r\n", "\n").split("\n")
    if not lines or lines[0].rstrip(" \t") != "---":
        return {}
    end = next((index for index in range(1, len(lines)) if lines[index].rstrip(" \t") == "---"), None)
    if end is None:
        return {}
    values: dict[str, object] = {}
    for index in range(1, end):
        localized = re.fullmatch(r"(profession|displayName|display_name):[ \t]*", lines[index])
        if localized:
            names = _localized_names(lines, index + 1, end)
            if names is not None:
                values[localized[1]] = names
            continue
        match = re.fullmatch(
            r"(name|description(?:_zh|_en)?|displayName|display_name(?:_en|_zh)?|triggers|dependencies|compatibility|version|tags|domains|functions|summary|aliases|purpose_name):[ \t]*(.*)",
            lines[index],
        )
        if match is None:
            continue
        key, value = match.groups()
        value = _strip_frontmatter_comment(value).strip()
        if key.startswith("description") or key == "summary":
            block = re.fullmatch(r"([|>])([+-]?)(?:[ \t]+#.*)?", value)
            if block:
                remaining = lines[index + 1:end]
                first = next((line for line in remaining if line.strip()), "")
                indent = len(first) - len(first.lstrip(" "))
                if indent:
                    content = []
                    for line in remaining:
                        if line.strip() and len(line) - len(line.lstrip(" ")) < indent:
                            break
                        content.append(line[indent:] if len(line) >= indent else "")
                    values[key] = _block_description(content, block.group(1), block.group(2))
            elif value:
                # Only indented continuation lines belong to this scalar.
                if value[0] in "'\"" and (len(value) == 1 or not value.endswith(value[0])):
                    parts = [value]
                    for line in lines[index + 1:end]:
                        if line and not line.startswith(" "):
                            break
                        parts.append(line.strip())
                    value = " ".join(parts)
                scalar = _plain_frontmatter_scalar(value)
                if scalar:
                    values[key] = scalar
            continue
        if key in {"triggers", "dependencies", "compatibility", "aliases", "tags", "domains", "functions"}:
            items = []
            valid = False
            if value.startswith("[") and value.endswith("]"):
                pieces = value[1:-1].split(",")
                if not value[1:-1].strip():
                    valid = True
                else:
                    parsed_items = [_plain_frontmatter_scalar(piece.strip()) for piece in pieces]
                    valid = bool(pieces) and all(item is not None for item in parsed_items)
                if valid and value[1:-1].strip():
                    items = [item for item in parsed_items if item is not None]
            elif value == "":
                remaining = lines[index + 1:end]
                first = next((line for line in remaining if line.strip()), "")
                indent = len(first) - len(first.lstrip(" "))
                if indent:
                    content = []
                    for line in remaining:
                        if line.strip() and len(line) - len(line.lstrip(" ")) < indent:
                            break
                        content.append(line[indent:] if len(line) >= indent else "")
                    if content and all(not line or line.startswith("- ") for line in content):
                        parsed_items = [_plain_frontmatter_scalar(line[2:].strip()) for line in content if line]
                        valid = bool(parsed_items) and all(item is not None for item in parsed_items)
                        if valid:
                            items = [item for item in parsed_items if item is not None]
            else:
                scalar = _plain_frontmatter_scalar(value)
                if scalar:
                    items = [scalar]
                    valid = True
            if valid:
                values[key] = items
            continue
        if value:
            scalar = _plain_frontmatter_scalar(value)
            if scalar:
                values[key] = scalar
    return values


def _localized_names(lines: list[str], start: int, end: int) -> dict[str, str] | None:
    """Read only a flat, two-space en/zh mapping.

    Unsupported YAML structures are deliberately left unknown.
    """
    values: dict[str, str] = {}
    for line in lines[start:end]:
        if not line.strip():
            continue
        prefix = line[: len(line) - len(line.lstrip(" \t"))]
        if "\t" in prefix:
            return None
        indent = len(prefix)
        if indent == 0:
            break
        if indent != 2:
            return None
        match = re.fullmatch(r"  (en|zh):[ \t]*(.*)", line)
        if match is None:
            return None
        key, raw = match.groups()
        scalar = _plain_frontmatter_scalar(raw)
        if scalar is None or key in values:
            return None
        values[key] = scalar
    return values or None


def _plain_frontmatter_scalar(value: str) -> str | None:
    value = _strip_frontmatter_comment(value).strip()
    if not value:
        return None
    if value.startswith("'"):
        if len(value) < 2 or not value.endswith("'"):
            return None
        return value[1:-1].replace("''", "'") or None
    if value.startswith('"'):
        try:
            scalar = json.loads(value)
        except json.JSONDecodeError:
            return None
        return scalar if isinstance(scalar, str) and scalar else None
    if (value.startswith(("{", "[", "&", "*", "!", "|", ">"))
            or value in {"-", "?"} or re.match(r"^(?:-|\?)\s", value)
            or re.search(r":(?:\s|$)", value)):
        return None
    return None if value.casefold() in {"null", "none", "~"} else value


def _strip_frontmatter_comment(value: str) -> str:
    quote = None
    escaped = False
    index = 0
    while index < len(value):
        char = value[index]
        if quote == '"':
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
        elif quote == "'":
            if char == "'":
                if index + 1 < len(value) and value[index + 1] == "'":
                    index += 1
                else:
                    quote = None
        elif char in {"'", '"'}:
            prefix = value[:index].rstrip()
            if not prefix or prefix.endswith(("[", ",")):
                quote = char
        elif char == "#" and (index == 0 or value[index - 1].isspace()):
            return value[:index].rstrip()
        index += 1
    return value.rstrip()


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


def _render_manifest(*, asset_id: str, kind: str, name: str, description: str, body_name: str, source_id: str,
                     catalog_metadata: dict[str, object]) -> str:
    description_literal = json.dumps(description, ensure_ascii=False).replace("\x7f", "\\u007f")
    triggers = catalog_metadata.get("triggers", [])
    dependencies = catalog_metadata.get("dependencies", [])
    compatibility = catalog_metadata.get("compatibility", [])
    source_metadata = {
        **{k: v for k, v in catalog_metadata.items() if k in {
            "name", "aliases", "summary", "purpose_name", "tags", "triggers", "domains", "functions",
            "description_zh", "description_en",
            "display_name", "displayName", "display_name_zh", "display_name_en"
        } and isinstance(v, (str, list))},
        "purpose_status": catalog_metadata["purpose_status"],
        "purpose_source": catalog_metadata["purpose_source"],
        "triggers_status": "declared" if "triggers" in catalog_metadata else "unknown",
        "dependencies_status": "declared" if "dependencies" in catalog_metadata else "unknown",
        "declared_version": catalog_metadata.get("version", "unknown"),
        "compatibility_status": "declared" if "compatibility" in catalog_metadata else "unknown",
        "provenance_status": catalog_metadata["provenance_status"],
    }
    # Keep localized fields searchable without indexing the package body as a purpose.
    for field, target in (("profession", "purpose_role_context"), ("displayName", "display_names"),
                          ("display_name", "display_names")):
        value = catalog_metadata.get(field)
        if isinstance(value, dict):
            source_metadata.setdefault(target, []).extend(value.values())
    lines = [
        f'id = "{_toml_string(asset_id)}"',
        f'type = "{kind}"',
        f'name = "{_toml_string(name)}"',
        f'description = {description_literal}',
        f'body = "{body_name}"',
        "tags = [" + ", ".join(
            json.dumps(value, ensure_ascii=False) for value in ["workbuddy", "imported", *triggers]
        ) + "]",
        *(["domains = " + json.dumps(catalog_metadata["domains"], ensure_ascii=False)]
          if "domains" in catalog_metadata else []),
        *(["functions = " + json.dumps(catalog_metadata["functions"], ensure_ascii=False)]
          if "functions" in catalog_metadata else []),
        "dependencies = [" + ", ".join(
            json.dumps(value, ensure_ascii=False) for value in dependencies
        ) + "]",
        'source = "workbuddy-public"',
        f'source_id = "{_toml_string(source_id)}"',
        'trust_level = "unreviewed"',
        f'version = "{_toml_string(str(catalog_metadata.get("version", "unknown")))}"',
        '',
        '[permissions]',
        'filesystem_read = "unknown"',
        'filesystem_write = "unknown"',
        'network = "unknown"',
        'shell = "unknown"',
        'subprocess = "unknown"',
        'credentials = "unknown"',
        '',
    ]
    if compatibility:
        hosts = ", ".join(json.dumps(value, ensure_ascii=False) for value in compatibility)
        lines.extend(["[compatibility]", "hosts = [" + hosts + "]", ""])
    lines.append("[source_metadata]")
    lines.extend(f"{key} = {json.dumps(value, ensure_ascii=False)}" for key, value in source_metadata.items())
    lines.append("")
    return "\n".join(lines)


def _toml_string(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")
