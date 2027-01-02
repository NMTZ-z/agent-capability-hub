from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Iterable

from ..semantic import SearchCandidate, entry_keywords, rank_search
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
        if schema_version != 4:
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

    def get(self, capability_id: str, capability_type: str | None = None, *,
            include_body: bool = True) -> Capability | None:
        columns = "*" if include_body else (
            "id, type, name, description, '' AS body, body_path, asset_path, tags_json, domains_json, "
            "functions_json, source, source_id, trust_level, version, permissions_json, compatibility_json, "
            "dependencies_json, catalog_status, readiness, execution_mode, risk_flags_json, catalog_origin, "
            "source_metadata_json")
        if capability_type is not None:
            row = self.connection.execute(
                f"SELECT {columns} FROM capabilities WHERE id = ? AND type = ?",
                (capability_id, capability_type),
            ).fetchone()
            return self._from_row(row) if row else None

        rows = self.connection.execute(
            f"SELECT {columns} FROM capabilities WHERE id = ? ORDER BY type",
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
        aliases=(),
    ) -> list[Capability]:
        if limit <= 0:
            return []
        candidates = self.search_candidates(query, types, domains, statuses, readiness)
        ranked = rank_search(query, candidates, min(limit, 100), aliases)
        return [item for row in ranked if (item := self.get(row.capability.id, row.capability.type))]

    def search_candidates(self, query, types=None, domains=None, statuses=None, readiness=None):
        terms = re.findall(r"[\w-]+", query, flags=re.UNICODE)
        if not terms:
            return []
        params, filters = [], ["1"]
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
        where = " AND ".join(filters)
        # Keep FTS body matches for discovery only. The semantic cache never holds bodies.
        fts = " AND ".join('"' + term + '"' for term in terms)
        join = "JOIN capabilities c ON c.id = f.capability_id AND c.type = f.capability_type"
        try:
            lexical = set(map(tuple, self.connection.execute(
                f"SELECT c.type,c.id FROM capabilities_fts f {join} WHERE capabilities_fts MATCH ? AND {where}",
                [fts, *params])))
        except sqlite3.OperationalError:
            lexical = set()
        if not lexical and len(terms) <= 64:
            columns = ("name", "description", "tags_json", "domains_json", "functions_json", "body")
            term_filter = "(" + " OR ".join(f"c.{col} LIKE ?" for col in columns) + ")"
            match = " AND ".join([term_filter] * len(terms))
            patterns = [f"%{term}%" for term in terms for _ in columns]
            lexical = set(map(tuple, self.connection.execute(
                f"SELECT c.type,c.id FROM capabilities c WHERE {where} AND {match}", [*params, *patterns])))
        rows = self.connection.execute(
            f"""SELECT id, type, name, description, tags_json, domains_json, functions_json,
                       source_metadata_json, substr(body, 1, 8192) AS intro FROM capabilities c WHERE {where} ORDER BY type, id""", params)
        return [SearchCandidate(Capability(
            id=r["id"], type=r["type"], name=r["name"], description=r["description"],
            tags=json.loads(r["tags_json"]), domains=json.loads(r["domains_json"]),
            functions=json.loads(r["functions_json"]), source_metadata=json.loads(r["source_metadata_json"]),
            entry_keywords=entry_keywords(r["intro"])
        ), (r["type"], r["id"]) in lexical) for r in rows]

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
