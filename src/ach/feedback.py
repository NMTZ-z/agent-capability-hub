from __future__ import annotations

import re
import sqlite3
import uuid
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from .registry.models import Capability
from .agent_identity import runtime_agent


VALID_USAGE_MODES = {
    "recommendation",
    "acquisition",
    "inspection",
    "pilot",
    "execution",
    "installation",
}
ACTUAL_USE_MODES = {"pilot", "execution"}
USAGE_MODE_GUIDANCE = {
    "recommendation": "Capability recommended, not actually used.",
    "acquisition": "Package acquired only; no task use or execution.",
    "inspection": "Body read, reviewed or statically checked only; not execution.",
    "pilot": "Actually applied in a task designed specifically to test this capability.",
    "execution": "Actually applied to a natural user task and influenced its output.",
    "installation": "Explicit Skill installation, loading or install compatibility verification.",
}
VALID_OUTCOMES = {"success", "failure", "blocked", "abandoned"}
VALID_ASSESSMENTS = {"useful", "mixed", "not_useful", "not_rated"}
VALID_ARTIFACT_VERIFICATIONS = {"yes", "no", "unknown"}
VALID_BLOCKERS = {
    "none",
    "missing_dependency",
    "credentials",
    "incompatible_agent",
    "bad_output",
    "unsafe_permissions",
    "platform",
    "unknown",
}
MIN_SUCCESSFUL_EVENTS_FOR_REVIEW = 3
MIN_VERIFIED_ARTIFACTS_FOR_REVIEW = 1
_EVENT_ID_PATTERN = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


def capability_read_metadata(capability: Capability, agent: str | None = None, *,
                             read_binding: dict[str, Any] | None = None) -> dict[str, Any]:
    """Infrastructure guidance only; never edit the capability body or record use."""
    identity = _optional_identifier(agent, "agent")
    return {
        "agent": {"identity": identity, "runtime": runtime_agent(identity)} if identity else None,
        "usage_feedback": {
            "contract_version": "2" if read_binding is not None else "1",
            "tool": "report_usage",
            "capability_id": capability.id,
            "capability_type": capability.type,
            "capability_version": capability.version,
            "identity_source": "caller_supplied" if identity is not None else None,
            "identity_guidance": (
                "Use the actual acting Agent's stable identity, not a runtime name or another "
                "Agent copied from a task template. The identity is caller supplied, not "
                "authentication or proof of profile registration."
            ),
            "reading_alone_is_not_usage": True,
            "verification_source": "caller_supplied",
            "server_verifies_artifact": False,
            "execution_requires_actual_use": True,
            "server_records_on_read": False,
            "report_after_actual_use_before_final_response": True,
            "guidance": (
                "After actually applying this capability and preparing the task result, call "
                "report_usage before your final response; do not wait for a separate user reminder. "
                "Report only capabilities that influenced the result and choose the observed outcome; "
                "do not default to success or verified. Search, resolve and read "
                "never prove execution. Report only the mode supported by what happened. "
                "Do not report execution for inspection. If the task is a deliberate test, use pilot."
            ),
            "report_arguments": {
                "capability_id": capability.id, "capability_type": capability.type, "agent": identity,
                **({"read_binding": dict(read_binding)} if read_binding is not None else {}),
            },
            "required_result_fields": {"usage_mode": sorted(VALID_USAGE_MODES), "outcome": sorted(VALID_OUTCOMES)},
            "optional_result_fields": {
                "assessment": sorted(VALID_ASSESSMENTS),
                "artifact_verification": sorted(VALID_ARTIFACT_VERIFICATIONS),
                "blocker": sorted(VALID_BLOCKERS),
                "event_id": "Use one opaque unique ID per use; reuse it only for retries.",
                "evidence_ref": "Optional relative artifact reference; no content, URLs, credentials or private identifiers.",
            },
            "usage_modes": dict(USAGE_MODE_GUIDANCE),
            "version_guidance": "Return the read binding unchanged; a changed or withdrawn package rejects new reports. Reports snapshot the verified version and source.",
            "privacy": {
                "stored_raw_task": False, "stored_raw_output": False, "stored_free_text_notes": False,
                "guidance": "Never send task text, output, notes, secrets or credentials in any report field.",
            },
        },
    }


@dataclass(frozen=True)
class UsageEvent:
    """A privacy-bounded, append-only report about one capability use."""

    event_id: str
    capability_id: str
    capability_type: str
    agent: str | None
    usage_mode: str
    outcome: str
    assessment: str
    artifact_verification: str
    blocker: str
    evidence_ref: str | None
    capability_version: str
    source_id: str
    trust_level: str
    catalog_status: str
    readiness: str
    execution_mode: str
    reported_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class UsageStoreError(ValueError):
    """Raised when the local feedback store cannot accept a safe event."""


class UsageStore:
    """Local append-only SQLite store for structured usage evidence."""

    SCHEMA_VERSION = 1

    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.connection = sqlite3.connect(path)
        except sqlite3.Error as exc:
            raise UsageStoreError(f"cannot open usage store: {path}: {exc}") from exc
        self.connection.row_factory = sqlite3.Row
        self._create_schema()

    def _create_schema(self) -> None:
        version = self.connection.execute("PRAGMA user_version").fetchone()[0]
        if version not in {0, self.SCHEMA_VERSION}:
            raise UsageStoreError(
                f"unsupported usage store schema {version}; preserve it and migrate explicitly"
            )
        self.connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS usage_events (
                event_id TEXT PRIMARY KEY,
                capability_id TEXT NOT NULL,
                capability_type TEXT NOT NULL,
                agent TEXT,
                usage_mode TEXT NOT NULL,
                outcome TEXT NOT NULL,
                assessment TEXT NOT NULL,
                artifact_verification TEXT NOT NULL,
                blocker TEXT NOT NULL,
                evidence_ref TEXT,
                capability_version TEXT NOT NULL,
                source_id TEXT NOT NULL,
                trust_level TEXT NOT NULL,
                catalog_status TEXT NOT NULL,
                readiness TEXT NOT NULL,
                execution_mode TEXT NOT NULL,
                reported_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS usage_events_capability_idx
                ON usage_events(capability_type, capability_id, reported_at);
            CREATE INDEX IF NOT EXISTS usage_events_agent_idx
                ON usage_events(agent, reported_at);
            CREATE TRIGGER IF NOT EXISTS usage_events_no_update
            BEFORE UPDATE ON usage_events
            BEGIN
                SELECT RAISE(ABORT, 'usage_events is append-only');
            END;
            CREATE TRIGGER IF NOT EXISTS usage_events_no_delete
            BEFORE DELETE ON usage_events
            BEGIN
                SELECT RAISE(ABORT, 'usage_events is append-only');
            END;
            """
        )
        self.connection.execute(f"PRAGMA user_version = {self.SCHEMA_VERSION}")
        self.connection.commit()

    def close(self) -> None:
        self.connection.close()

    def __enter__(self) -> "UsageStore":
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()

    def append(self, event: UsageEvent) -> bool:
        """Append an event; a repeated event_id is treated as an idempotent retry."""

        try:
            with self.connection:
                cursor = self.connection.execute(
                    """
                    INSERT OR IGNORE INTO usage_events (
                        event_id, capability_id, capability_type, agent, usage_mode,
                        outcome, assessment, artifact_verification, blocker, evidence_ref,
                        capability_version, source_id, trust_level, catalog_status,
                        readiness, execution_mode, reported_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        event.event_id,
                        event.capability_id,
                        event.capability_type,
                        event.agent,
                        event.usage_mode,
                        event.outcome,
                        event.assessment,
                        event.artifact_verification,
                        event.blocker,
                        event.evidence_ref,
                        event.capability_version,
                        event.source_id,
                        event.trust_level,
                        event.catalog_status,
                        event.readiness,
                        event.execution_mode,
                        event.reported_at,
                    ),
                )
                if cursor.rowcount == 0:
                    saved = self.connection.execute(
                        "SELECT * FROM usage_events WHERE event_id = ?", (event.event_id,)
                    ).fetchone()
                    if any(saved[key] != value for key, value in event.to_dict().items() if key != "reported_at"):
                        raise UsageStoreError("event_id already belongs to a different usage report")
            return cursor.rowcount == 1
        except sqlite3.Error as exc:
            raise UsageStoreError(f"cannot append usage event: {exc}") from exc

    def get(self, event_id: str) -> UsageEvent | None:
        row = self.connection.execute("SELECT * FROM usage_events WHERE event_id = ?", (event_id,)).fetchone()
        return UsageEvent(**dict(row)) if row is not None else None

    def metrics(
        self,
        *,
        capability_id: str | None = None,
        capability_type: str | None = None,
        agent: str | None = None,
        window_days: int = 30,
    ) -> dict[str, Any]:
        if not isinstance(window_days, int) or not 1 <= window_days <= 3650:
            raise ValueError("window_days must be between 1 and 3650")

        since = _utc_now() - timedelta(days=window_days)
        filters = ["reported_at >= ?"]
        params: list[object] = [_format_timestamp(since)]
        if capability_id is not None:
            filters.append("capability_id = ?")
            params.append(capability_id)
        if capability_type is not None:
            filters.append("capability_type = ?")
            params.append(capability_type)
        if agent is not None:
            filters.append("agent = ?")
            params.append(agent)

        rows = self.connection.execute(
            f"SELECT * FROM usage_events WHERE {' AND '.join(filters)} ORDER BY reported_at DESC",
            params,
        ).fetchall()
        return _metrics_from_rows(rows, window_days=window_days, since=_format_timestamp(since), filters={
            "capability_id": capability_id,
            "capability_type": capability_type,
            "agent": agent,
        })


def build_usage_event(
    capability: Capability,
    *,
    agent: str | None,
    usage_mode: str,
    outcome: str,
    assessment: str = "not_rated",
    artifact_verification: str = "unknown",
    blocker: str = "none",
    evidence_ref: str | None = None,
    event_id: str | None = None,
    reported_at: datetime | None = None,
) -> UsageEvent:
    """Validate a report and snapshot current capability metadata."""

    if usage_mode not in VALID_USAGE_MODES:
        raise ValueError(f"unsupported usage_mode: {usage_mode!r}")
    if outcome not in VALID_OUTCOMES:
        raise ValueError(f"unsupported outcome: {outcome!r}")
    if assessment not in VALID_ASSESSMENTS:
        raise ValueError(f"unsupported assessment: {assessment!r}")
    if artifact_verification not in VALID_ARTIFACT_VERIFICATIONS:
        raise ValueError(f"unsupported artifact_verification: {artifact_verification!r}")
    if blocker not in VALID_BLOCKERS:
        raise ValueError(f"unsupported blocker: {blocker!r}")

    normalized_agent = _optional_identifier(agent, "agent")
    normalized_event_id = event_id or str(uuid.uuid4())
    if not _EVENT_ID_PATTERN.fullmatch(normalized_event_id):
        raise ValueError("event_id must contain only letters, numbers, '.', '_' ':' or '-'")
    normalized_evidence = _evidence_reference(evidence_ref)
    # Usage pointers are identifiers, not an alternate free-text feedback field.
    # Keep the shared governance reference validator backward-compatible.
    if normalized_evidence is not None and (
        not re.fullmatch(r"[\w./:\\-]{1,512}", normalized_evidence)
        or normalized_evidence.lower().startswith(("http:", "https:"))
    ):
        raise ValueError("usage evidence_ref must be a path or opaque reference, without prose, URLs, query or fragment")
    if usage_mode in ACTUAL_USE_MODES and artifact_verification == "yes" and not normalized_evidence:
        raise ValueError("verified actual use requires an evidence_ref")
    timestamp = reported_at or _utc_now()
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)

    return UsageEvent(
        event_id=normalized_event_id,
        capability_id=capability.id,
        capability_type=capability.type,
        agent=normalized_agent,
        usage_mode=usage_mode,
        outcome=outcome,
        assessment=assessment,
        artifact_verification=artifact_verification,
        blocker=blocker,
        evidence_ref=normalized_evidence,
        capability_version=capability.version,
        source_id=capability.source_id,
        trust_level=capability.trust_level,
        catalog_status=capability.catalog_status,
        readiness=capability.readiness,
        execution_mode=capability.execution_mode,
        reported_at=_format_timestamp(timestamp),
    )


def empty_usage_metrics(
    *,
    window_days: int = 30,
    capability_id: str | None = None,
    capability_type: str | None = None,
    agent: str | None = None,
) -> dict[str, Any]:
    """Return the same stable metrics envelope when no usage DB exists yet."""

    if not isinstance(window_days, int) or not 1 <= window_days <= 3650:
        raise ValueError("window_days must be between 1 and 3650")
    since = _utc_now() - timedelta(days=window_days)
    return _metrics_from_rows(
        [],
        window_days=window_days,
        since=_format_timestamp(since),
        filters={
            "capability_id": capability_id,
            "capability_type": capability_type,
            "agent": agent,
        },
    )


def usage_database_path(root: Path) -> Path:
    return root / "registry" / "usage.db"


def record_usage_report(
    root: Path,
    *,
    capability_id: str,
    capability_type: str,
    agent: str | None,
    usage_mode: str,
    outcome: str,
    assessment: str = "not_rated",
    artifact_verification: str = "unknown",
    blocker: str = "none",
    evidence_ref: str | None = None,
    event_id: str | None = None,
    read_binding: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Record caller-reported feedback against freshly validated capability bytes."""
    from .capability_resources import capability_binding, read_capability
    from .maintainer_library import MaintainerLibrary
    from .review_choice_library import ReviewChoiceLibrary

    saved = None
    if isinstance(event_id, str) and usage_database_path(root).exists():
        with UsageStore(usage_database_path(root)) as store:
            saved = store.get(event_id)
    if saved is not None:
        capability = Capability(id=saved.capability_id, type=saved.capability_type, name=saved.capability_id,
            version=saved.capability_version, source_id=saved.source_id, trust_level=saved.trust_level,
            catalog_status=saved.catalog_status, readiness=saved.readiness, execution_mode=saved.execution_mode)
        if (capability_id, capability_type) != (saved.capability_id, saved.capability_type):
            raise ValueError("event_id already belongs to a different capability")
        # A retry confirms the original receipt without requiring a still-active package.
        expected = {"id": saved.capability_id, "type": saved.capability_type, "version": saved.capability_version}
        accepted = (expected, {**expected, "manifest_digest": saved.source_id},
                    {"id": saved.capability_id, "type": saved.capability_type,
                     "release_id": saved.capability_version, "manifest_digest": saved.source_id})
        if read_binding is not None and read_binding not in accepted:
            raise ValueError("event_id read binding conflicts with the original report")
    else:
        value = read_capability(root, capability_id, capability_type, agent,
                                require_guidance=usage_mode != "acquisition",
                                read_binding=read_binding)
        if "manifest_digest" in value and read_binding is None:
            raise ValueError("managed feedback requires the read binding")
        if read_binding is not None and read_binding != capability_binding(value):
            raise ValueError("read binding changed or incomplete; read the capability again")
        if "catalog_source_metadata" in value:
            capability = ReviewChoiceLibrary._capability(value)
        elif "manifest_digest" in value:
            capability = MaintainerLibrary._capability(value)
        else:
            capability = Capability(**{key: value[key] for key in Capability.__dataclass_fields__ if key in value})

    event = build_usage_event(
        capability,
        agent=agent,
        usage_mode=usage_mode,
        outcome=outcome,
        assessment=assessment,
        artifact_verification=artifact_verification,
        blocker=blocker,
        evidence_ref=evidence_ref,
        event_id=event_id,
    )
    with UsageStore(usage_database_path(root)) as store:
        changed = store.append(event)
    return {
        "ok": True,
        "status": "recorded" if changed else "duplicate",
        "changed": changed,
        "event_id": event.event_id,
        "capability": {
            "id": capability.id,
            "type": capability.type,
            "version": capability.version,
            "source_id": capability.source_id,
            "catalog_status": capability.catalog_status,
        },
        "privacy": {
            "stored_raw_task": False,
            "stored_raw_output": False,
            "stored_free_text_notes": False,
        },
    }


def read_usage_metrics(
    root: Path,
    *,
    capability_id: str | None = None,
    capability_type: str | None = None,
    agent: str | None = None,
    window_days: int = 30,
) -> dict[str, Any]:
    """Read metrics without creating a usage database when none exists."""

    normalized_agent = _optional_identifier(agent, "agent")
    path = usage_database_path(root)
    if not path.is_file():
        return empty_usage_metrics(
            window_days=window_days,
            capability_id=capability_id,
            capability_type=capability_type,
            agent=normalized_agent,
        )
    with UsageStore(path) as store:
        return store.metrics(
            capability_id=capability_id,
            capability_type=capability_type,
            agent=normalized_agent,
            window_days=window_days,
        )


def _metrics_from_rows(
    rows: list[sqlite3.Row],
    *,
    window_days: int,
    since: str,
    filters: dict[str, Any],
) -> dict[str, Any]:
    outcomes = Counter(row["outcome"] for row in rows)
    assessments = Counter(row["assessment"] for row in rows)
    artifact_verification = Counter(row["artifact_verification"] for row in rows)
    blockers = Counter(row["blocker"] for row in rows if row["blocker"] != "none")
    agents = Counter(row["agent"] for row in rows if row["agent"])
    by_capability: dict[str, dict[str, Any]] = {}
    version_groups: dict[tuple[str, str, str, str], list[sqlite3.Row]] = {}
    for row in rows:
        key = f'{row["capability_type"]}:{row["capability_id"]}'
        item = by_capability.setdefault(key, {
            "events": 0, "successes": 0, "verified_successes": 0,
            "usage_modes": _counter_with_zeroes(Counter(), VALID_USAGE_MODES),
        })
        item["events"] += 1
        item["usage_modes"][row["usage_mode"]] += 1
        version_groups.setdefault((row["capability_type"], row["capability_id"], row["capability_version"], row["source_id"]), []).append(row)
        if row["outcome"] == "success":
            item["successes"] += 1
        if row["outcome"] == "success" and row["artifact_verification"] == "yes":
            item["verified_successes"] += 1

    evidence_references = sum(1 for row in rows if row["evidence_ref"])
    version_hints = []
    for (kind, identifier, version, source_id), group in sorted(version_groups.items()):
        evidence = _actual_use_evidence(group)
        version_hints.append({
            "capability_type": kind, "capability_id": identifier, "capability_version": version, "source_id": source_id,
            "actual_use": evidence, **_promotion_hint(evidence),
        })
    candidates = [item for item in version_hints if item["candidate_for_manual_review"]]
    hint = _promotion_hint(_actual_use_evidence(rows))
    hint["candidate_for_manual_review"] = bool(candidates)
    if not candidates and hint["reasons"] == ["human_review_required"]:
        hint["reasons"].insert(0, "no_single_capability_version_meets_threshold")
    if candidates:
        hint["reasons"] = ["human_review_required"]
    hint["by_capability_version"] = version_hints
    hint["evidence_modes"] = sorted(ACTUAL_USE_MODES)

    return {
        "window_days": window_days,
        "since": since,
        "filters": filters,
        "events": len(rows),
        "usage_modes": _counter_with_zeroes(Counter(row["usage_mode"] for row in rows), VALID_USAGE_MODES),
        "actual_use": _actual_use_evidence(rows),
        "outcomes": _counter_with_zeroes(outcomes, VALID_OUTCOMES),
        "assessments": _counter_with_zeroes(assessments, VALID_ASSESSMENTS),
        "artifact_verification": _counter_with_zeroes(
            artifact_verification, VALID_ARTIFACT_VERIFICATIONS
        ),
        "blockers": dict(sorted(blockers.items())),
        "agents": dict(sorted(agents.items())),
        "evidence_references": evidence_references,
        "by_capability": dict(sorted(by_capability.items())),
        "promotion_hint": hint,
        "privacy": {
            "stored_raw_task": False,
            "stored_raw_output": False,
            "stored_free_text_notes": False,
        },
    }


def _actual_use_evidence(rows: list[sqlite3.Row]) -> dict[str, int]:
    actual = [row for row in rows if row["usage_mode"] in ACTUAL_USE_MODES]
    successes = [row for row in actual if row["outcome"] == "success"]
    return {
        "events": len(actual),
        "successful_events": len(successes),
        "verified_successes": sum(row["artifact_verification"] == "yes" for row in successes),
        "successful_evidence_references": sum(bool(row["evidence_ref"]) for row in successes),
    }


def _promotion_hint(evidence: dict[str, int]) -> dict[str, Any]:
    reasons = []
    if evidence["successful_events"] < MIN_SUCCESSFUL_EVENTS_FOR_REVIEW:
        reasons.append("fewer_than_three_successful_events")
    if evidence["verified_successes"] < MIN_VERIFIED_ARTIFACTS_FOR_REVIEW:
        reasons.append("no_verified_success_artifact")
    if not evidence["successful_evidence_references"]:
        reasons.append("no_evidence_reference")
    return {"candidate_for_manual_review": not reasons, "reasons": reasons + ["human_review_required"]}


def _counter_with_zeroes(counter: Counter[str], allowed: set[str]) -> dict[str, int]:
    return {key: counter.get(key, 0) for key in sorted(allowed)}


def _optional_identifier(value: str | None, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string or null")
    normalized = value.strip().lower()
    if not re.fullmatch(r"[\w.:-]{1,128}", normalized):
        raise ValueError(f"{field_name} must be a short identifier using letters, numbers, '.', '_', ':' or '-'")
    return normalized


def _evidence_reference(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("evidence_ref must be a string or null")
    normalized = value.strip()
    if not normalized or len(normalized) > 512 or "\n" in normalized or "\r" in normalized:
        raise ValueError("evidence_ref must be a short single-line reference")
    path = PurePosixPath(normalized.replace("\\", "/"))
    if path.is_absolute() or ".." in path.parts:
        raise ValueError("evidence_ref must be a relative reference without '..'")
    return normalized


def normalize_evidence_reference(value: str | None) -> str | None:
    """Validate and normalize a short evidence pointer for governance callers."""

    return _evidence_reference(value)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _format_timestamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
