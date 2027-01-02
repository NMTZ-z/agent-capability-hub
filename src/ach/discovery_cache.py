"""Metadata snapshots for discovery only. No body reads or grants are cached."""
from __future__ import annotations

from dataclasses import dataclass
import time

from . import local_git_source as fs
from .maintainer_results import digest


_SWEEP_SECONDS = 2.0


@dataclass(frozen=True)
class Control:
    root: tuple
    membership: tuple
    authority: tuple
    withdrawn: bool


@dataclass(frozen=True)
class DiscoveryView:
    library: object
    control: Control | None
    entries: dict
    rows: list
    observed: float


def _control(lib):
    # Always observe trust, versions and source state, independently of the sweep timer.
    root = lib._safe(lib.base)
    runs = fs.observe_tree(lib._safe(root / "runs"))
    revisions = []
    for path in runs:
        if path.endswith("/trust.json") and path.count("/") == 1:
            record = lib._read_json(root / "runs" / path)
            events = record.get("events", [])
            withdrawn = bool(events and events[-1].get("kind") == "withdraw")
            revisions.append((path, digest(record), withdrawn))
    membership = tuple(fs.observe_path(lib._safe(root / path))
                       for path in ("entries", "entries/skills", "entries/experts"))
    authority = (runs, tuple(sorted(revisions)), fs.observe_tree(lib._safe(root / "sources")),
                 fs.observe_tree(lib._safe(root / "versions")), fs.observe_path(root / "active.json"),
                 lib._names_digest())
    return Control(fs.observe_path(root), membership, authority,
                   bool(revisions) and all(revoked for _, _, revoked in revisions))


def _entries(lib):
    trees = {}
    for path, signature in fs.observe_tree(lib._safe(lib.base / "entries")).items():
        parts = path.split("/", 2)
        if len(parts) >= 2 and parts[0] in ("skills", "experts"):
            trees.setdefault("/".join(parts[:2]), {})[parts[2] if len(parts) == 3 else ""] = signature
    return trees


def _item(row):
    cap = row.capability
    return cap.type + "s/" + cap.id


def _unchanged(lib, entries, items):
    return all(fs.observe_tree(lib._entry(key)) == entries[key] for key in items if key in entries)


def snapshot(lib, *, eager, recheck=()):
    if not lib.base.exists():
        lib._discovery = None
        return DiscoveryView(lib, None, {}, lib.search("", _candidates=True), 0)
    cached = lib._discovery
    if cached and not lib._discovery_lock.locked():
        with lib._locked(shared=True):
            control = _control(lib)
            if control == cached.control:
                if not eager and not recheck and time.monotonic() - cached.observed < _SWEEP_SECONDS:
                    return cached
                if eager and _entries(lib) == cached.entries:
                    return cached

    with lib._discovery_lock:
        cached = lib._discovery
        with lib._locked(shared=True):
            control = _control(lib)
            if control.withdrawn:
                lib._discovery = DiscoveryView(lib, control, {}, [], time.monotonic())
                return lib._discovery
            # Observe every package only at startup, on topology changes, or once
            # per window. Every item leaving the server is checked separately.
            now = time.monotonic()
            if (cached and not eager and control.membership == cached.control.membership
                    and control.authority == cached.control.authority and now - cached.observed < _SWEEP_SECONDS):
                if not recheck and control == cached.control:
                    return cached
                entries, now = cached.entries.copy(), cached.observed
                for key in recheck:
                    if key in entries:
                        entries[key] = fs.observe_tree(lib._entry(key))
            else:
                entries = _entries(lib)
        if cached and cached.control.authority == control.authority:
            changed = {k for k in entries if entries[k] != cached.entries.get(k)}
            if not changed and cached.control == control and cached.entries.keys() == entries.keys():
                rows = cached.rows
            else:
                kept = {_item(r): r for r in cached.rows if _item(r) in entries and _item(r) not in changed}
                for row in lib.search("", _candidates=True, _changed=changed):
                    kept[_item(row)] = row
                rows = [kept[k] for k in sorted(kept, key=lambda k: (not k.startswith("skills/"), k))]
        else:
            changed = None
            rows = lib.search("", _candidates=True)
        with lib._locked(shared=True):
            if (_control(lib) != control or
                    not (_entries(lib) == entries if changed is None else _unchanged(lib, entries, changed))):
                raise ValueError("review-choice catalog changed during discovery")
            lib._discovery = DiscoveryView(lib, control, entries, rows, time.monotonic() if changed is None else now)
            return lib._discovery


def discover(lib, render):
    keys = set()
    for _ in range(2):
        view = snapshot(lib, eager=False, recheck=keys)
        result = render(view)
        if view.control is None:
            if lib.base.exists():
                raise ValueError("review-choice catalog changed during discovery")
            return result
        visible = [*result.get("items", ()), *result.get("selected", ()), *result.get("suggestions", ()),
                   *result.get("did_you_mean", ())]
        keys = {r["type"] + "s/" + r["id"] for r in visible if "id" in r and "type" in r}
        with lib._locked(shared=True):
            if _control(lib) != view.control:
                raise ValueError("review-choice catalog changed during discovery")
            if _unchanged(lib, view.entries, keys):
                return result
        # An in-place edit does not update the parent directory. Reconcile it
        # once, outside the shared lock, and rank again before sending anything.
    raise ValueError("review-choice entry changed during discovery")
