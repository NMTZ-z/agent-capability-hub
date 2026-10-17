from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Iterable

from .models import Capability


class AmbiguousCapabilityError(ValueError):
    """Raised when an id exists for more than one capability type."""


class CapabilityStore:
    """SQLite/FTS5 index whose contents can always be rebuilt from the library."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(path)
        self.connection.row_factory = sqlite3.Row
        self._create_schema()

    def _create_schema(self) -> None:
        schema_version = self.connection.execute("PRAGMA user_version").fetchone()[0]
        if schema_version != 4:
            self.connection.executescript(
                """
                DROP TABLE IF EXISTS capabilities_fts;
                DROP TABLE IF EXISTS capabilities;
                """
            )
        self.connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS capabilities (
                id TEXT NOT NULL,
                type TEXT NOT NULL,
                name TEXT NOT NULL,
                description TEXT NOT NULL,
                body TEXT NOT NULL,
                body_path TEXT NOT NULL,
                asset_path TEXT NOT NULL,
                tags_json TEXT NOT NULL,
                domains_json TEXT NOT NULL,
                functions_json TEXT NOT NULL,
                source TEXT NOT NULL,
                source_id TEXT NOT NULL,
                trust_level TEXT NOT NULL,
                version TEXT NOT NULL,
                permissions_json TEXT NOT NULL,
                compatibility_json TEXT NOT NULL,
                dependencies_json TEXT NOT NULL,
                catalog_status TEXT NOT NULL,
                readiness TEXT NOT NULL,
                execution_mode TEXT NOT NULL,
                risk_flags_json TEXT NOT NULL,
                catalog_origin TEXT NOT NULL,
                source_metadata_json TEXT NOT NULL,
                PRIMARY KEY (type, id)
            );
            CREATE VIRTUAL TABLE IF NOT EXISTS capabilities_fts USING fts5(
                capability_id UNINDEXED,
                capability_type UNINDEXED,
                name,
                description,
                tags,
                domains,
                functions,
                body
            );
            """
        )
        self.connection.execute("PRAGMA user_version = 4")
        self.connection.commit()

    def close(self) -> None:
        self.connection.close()

    def __enter__(self) -> "CapabilityStore":
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()

    def rebuild(self, capabilities: Iterable[Capability]) -> int:
        items = list(capabilities)
        with self.connection:
            self.connection.execute("DELETE FROM capabilities")
            self.connection.execute("DELETE FROM capabilities_fts")
            for item in items:
                self.connection.execute(
                    """
                    INSERT INTO capabilities (
                        id, type, name, description, body, body_path, asset_path,
                        tags_json, domains_json, functions_json, source, source_id,
                        trust_level, version, permissions_json, compatibility_json,
                        dependencies_json, catalog_status, readiness, execution_mode,
                        risk_flags_json, catalog_origin, source_metadata_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item.id,
                        item.type,
                        item.name,
                        item.description,
                        item.body,
                        item.body_path,
                        item.asset_path,
                        json.dumps(item.tags, ensure_ascii=False),
                        json.dumps(item.domains, ensure_ascii=False),
                        json.dumps(item.functions, ensure_ascii=False),
                        item.source,
                        item.source_id,
                        item.trust_level,
                        item.version,
                        json.dumps(item.permissions, ensure_ascii=False, sort_keys=True),
                        json.dumps(item.compatibility, ensure_ascii=False, sort_keys=True),
                        json.dumps(item.dependencies, ensure_ascii=False),
                        item.catalog_status,
                        item.readiness,
                        item.execution_mode,
                        json.dumps(item.risk_flags, ensure_ascii=False),
                        item.catalog_origin,
                        json.dumps(item.source_metadata, ensure_ascii=False, sort_keys=True),
                    ),
                )
                self.connection.execute(
                    "INSERT INTO capabilities_fts VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        item.id,
                        item.type,
                        item.name,
                        item.description,
                        " ".join(item.tags),
                        " ".join(item.domains),
                        " ".join(item.functions),
                        item.body,
                    ),
                )
        return len(items)

    def get(self, capability_id: str, capability_type: str | None = None) -> Capability | None:
        if capability_type is not None:
            row = self.connection.execute(
                "SELECT * FROM capabilities WHERE id = ? AND type = ?",
                (capability_id, capability_type),
            ).fetchone()
            return self._from_row(row) if row else None

        rows = self.connection.execute(
            "SELECT * FROM capabilities WHERE id = ? ORDER BY type",
            (capability_id,),
        ).fetchall()
        if len(rows) > 1:
            raise AmbiguousCapabilityError(
                f"capability id {capability_id!r} is used by multiple types; specify capability_type"
            )
        return self._from_row(rows[0]) if rows else None

    def search(
        self,
        query: str,
        types: list[str] | None = None,
        limit: int = 20,
        *,
        domains: list[str] | None = None,
        statuses: list[str] | None = None,
        readiness: list[str] | None = None,
    ) -> list[Capability]:
        if not query.strip() or limit <= 0:
            return []
        safe_limit = min(limit, 100)
        terms = re.findall(r"[\w-]+", query, flags=re.UNICODE)
        if not terms:
            return []
        fts_query = " AND ".join('"' + term.replace('"', '""') + '"' for term in terms)
        params: list[object] = [fts_query]
        filters = ["capabilities_fts MATCH ?"]
        if types:
            placeholders = ",".join("?" for _ in types)
            filters.append(f"c.type IN ({placeholders})")
            params.extend(types)
        if domains:
            domain_filters = " OR ".join("c.domains_json LIKE ?" for _ in domains)
            filters.append(f"({domain_filters})")
            params.extend(f'%"{domain}"%' for domain in domains)
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            filters.append(f"c.catalog_status IN ({placeholders})")
            params.extend(statuses)
        if readiness:
            placeholders = ",".join("?" for _ in readiness)
            filters.append(f"c.readiness IN ({placeholders})")
            params.extend(readiness)
        params.append(safe_limit)
        try:
            rows = self.connection.execute(
                f"""
                SELECT c.*
                FROM capabilities_fts AS f
                JOIN capabilities AS c
                  ON c.id = f.capability_id AND c.type = f.capability_type
                WHERE {' AND '.join(filters)}
                ORDER BY bm25(capabilities_fts), c.id
                LIMIT ?
                """,
                params,
            ).fetchall()
        except sqlite3.OperationalError:
            rows = []

        if not rows:
            rows = self._like_search(terms, types, safe_limit, domains, statuses, readiness)
        return [self._from_row(row) for row in rows]

    def _like_search(
        self,
        terms: list[str],
        types: list[str] | None,
        limit: int,
        domains: list[str] | None,
        statuses: list[str] | None,
        readiness: list[str] | None,
    ) -> list[sqlite3.Row]:
        predicates = []
        params: list[object] = []
        for term in terms:
            pattern = f"%{term}%"
            predicates.append("(c.name LIKE ? OR c.description LIKE ? OR c.tags_json LIKE ? OR c.domains_json LIKE ? OR c.functions_json LIKE ? OR c.body LIKE ?)")
            params.extend([pattern] * 6)
        filters = list(predicates)
        if types:
            placeholders = ",".join("?" for _ in types)
            filters.append(f"c.type IN ({placeholders})")
            params.extend(types)
        if domains:
            filters.append("(" + " OR ".join("c.domains_json LIKE ?" for _ in domains) + ")")
            params.extend(f'%"{domain}"%' for domain in domains)
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            filters.append(f"c.catalog_status IN ({placeholders})")
            params.extend(statuses)
        if readiness:
            placeholders = ",".join("?" for _ in readiness)
            filters.append(f"c.readiness IN ({placeholders})")
            params.extend(readiness)
        params.append(limit)
        return self.connection.execute(
            f"SELECT c.* FROM capabilities AS c WHERE {' AND '.join(filters)} ORDER BY c.id LIMIT ?",
            params,
        ).fetchall()

    @staticmethod
    def _from_row(row: sqlite3.Row) -> Capability:
        return Capability(
            id=row["id"],
            type=row["type"],
            name=row["name"],
            description=row["description"],
            body=row["body"],
            body_path=row["body_path"],
            asset_path=row["asset_path"],
            tags=json.loads(row["tags_json"]),
            domains=json.loads(row["domains_json"]),
            functions=json.loads(row["functions_json"]),
            source=row["source"],
            source_id=row["source_id"],
            trust_level=row["trust_level"],
            version=row["version"],
            permissions=json.loads(row["permissions_json"]),
            compatibility=json.loads(row["compatibility_json"]),
            dependencies=json.loads(row["dependencies_json"]),
            catalog_status=row["catalog_status"],
            readiness=row["readiness"],
            execution_mode=row["execution_mode"],
            risk_flags=json.loads(row["risk_flags_json"]),
            catalog_origin=row["catalog_origin"],
            source_metadata=json.loads(row["source_metadata_json"]),
        )
