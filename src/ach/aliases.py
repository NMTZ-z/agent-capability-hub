"""Per-library, typed name overrides. Only the local CLI can change the file."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat
import tempfile
import unicodedata

FILE = ".ach-aliases.json"
TYPES = ("skill", "expert", "workflow")
MAX_BYTES = 256 * 1024


def normalize(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).lower().split())


def _entry(name, kind, identifier):
    if not isinstance(name, str) or kind not in TYPES or not isinstance(identifier, str):
        raise ValueError("alias must specify name, type and id")
    name = normalize(name)
    if not re.fullmatch(r"[\w .+\-]{1,64}", name) or not any(ch.isalnum() for ch in name):
        raise ValueError("unsupported alias")
    if not re.fullmatch(r"@?[\w][\w.+-]{0,127}", identifier):
        raise ValueError("invalid alias target ID")
    return name, kind, identifier


def load_aliases(root: Path):
    path = Path(root) / FILE
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return ()
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("aliases require a regular file")
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("alias file too large")
    obj = json.loads(data.decode("utf-8"))
    if (not isinstance(obj, dict) or set(obj) != {"version", "aliases"} or obj["version"] != 1
            or not isinstance(obj["aliases"], list)):
        raise ValueError("invalid alias file")
    entries = {}
    for row in obj["aliases"]:
        if not isinstance(row, dict) or set(row) != {"name", "type", "id"}:
            raise ValueError("malformed alias")
        name, kind, key = _entry(row["name"], row["type"], row["id"])
        if (name, kind) in entries:
            raise ValueError("duplicate typed alias")
        entries[name, kind] = key
    return tuple((a, t, k) for (a, t), k in sorted(entries.items()))


def alias_page(root, offset=0, limit=50):
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("invalid alias page")
    rows = load_aliases(root)
    return {"items": [{"name": a, "type": t, "id": k} for a, t, k in rows[offset:offset+limit]],
            "total": len(rows), "next_offset": offset + limit if offset + limit < len(rows) else None,
            "execution_authorized": False}


def edit_alias(root, action, name, kind, identifier=None):
    import fcntl
    name, kind, _ = _entry(name, kind, identifier if action == "add" else "unused")
    if action not in ("add", "remove"):
        raise ValueError("unknown alias action")
    root.mkdir(parents=True, exist_ok=True)
    # Lock the directory so the lock survives atomic replacement, with no sidecar file.
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        entries = {(a, t): k for a, t, k in load_aliases(root)}
        current = entries.get((name, kind))
        if action == "add" and current not in (None, identifier):
            raise ValueError("alias already assigned, remove that typed alias first")
        if current == identifier:
            return {"changed": False}
        if action == "add":
            entries[name, kind] = identifier
        else:
            del entries[name, kind]
        payload = {"version": 1, "aliases": [
            {"name": a, "type": t, "id": k} for (a, t), k in sorted(entries.items())]}
        data = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode()
        if len(data) > MAX_BYTES:
            raise ValueError("alias file too large")
        with tempfile.NamedTemporaryFile(dir=root, prefix=FILE+"-", delete=False) as tmp:
            path = Path(tmp.name)
            try:
                tmp.write(data)
                tmp.flush()
                os.fsync(tmp.fileno())
                os.replace(path, root / FILE)
            finally:
                path.unlink(missing_ok=True)
        return {"changed": True, "name": name, "type": kind, "id": identifier or current}
    finally:
        os.close(fd)
