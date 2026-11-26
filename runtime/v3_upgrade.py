"""Safe v2 -> v3 Swarm storage export and idempotent schema initialization."""
from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SWARM_SCHEMA_VERSION = "acs-swarm/3.0"
V2_EXPORT_SCHEMA_VERSION = "acs-v2-export/1"
V2_EXPORT_TABLES: tuple[str, ...] = (
    "collaboration_projects",
    "collaboration_routes",
    "collaboration_team_members",
    "collaboration_messages",
    "collaboration_responses",
    "collaboration_notifications",
)
SCHEMA_SQL_PATH = Path(__file__).resolve().with_name("swarm_schema.sql")


@dataclass(frozen=True)
class ExportedTableArtifact:
    table: str
    path: Path
    row_count: int
    sha256: str


@dataclass(frozen=True)
class V2ExportResult:
    archive_dir: Path
    manifest_path: Path
    exported_at: str
    total_rows: int
    tables: tuple[ExportedTableArtifact, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema_version": V2_EXPORT_SCHEMA_VERSION,
            "archive_dir": str(self.archive_dir),
            "manifest_path": str(self.manifest_path),
            "exported_at": self.exported_at,
            "total_rows": self.total_rows,
            "tables": [
                {
                    "table": item.table,
                    "path": str(item.path),
                    "row_count": item.row_count,
                    "sha256": item.sha256,
                }
                for item in self.tables
            ],
        }


@dataclass(frozen=True)
class V3UpgradeReport:
    schema_version: str
    already_initialized: bool
    export: V2ExportResult | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "already_initialized": self.already_initialized,
            "export": self.export.as_dict() if self.export is not None else None,
        }


def default_v2_archive_dir(home_dir: str | Path | None = None, *, stamp: str | None = None) -> Path:
    home = Path(home_dir) if home_dir is not None else Path.home()
    tag = stamp or datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return home / ".acs" / "archive" / "v2-export" / tag


def _mark_read_only(path: Path) -> None:
    try:
        if os.name == "nt":
            os.chmod(path, stat.S_IREAD)
        else:
            os.chmod(path, 0o444)
    except OSError:
        pass


def _json_default(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    return str(value)


def _extract_rows_from_connection(connection: Any) -> dict[str, list[dict[str, Any]]]:
    extracted: dict[str, list[dict[str, Any]]] = {}
    with connection.cursor() as cursor:
        for table in V2_EXPORT_TABLES:
            try:
                cursor.execute(f"SELECT * FROM {table}")  # noqa: S608 - fixed allowlisted table names
                columns = [desc[0] for desc in (cursor.description or ())]
                rows = cursor.fetchall()
            except Exception:
                # Table absent or unreadable in legacy store; skip cleanly.
                rollback = getattr(connection, "rollback", None)
                if callable(rollback):
                    try:
                        rollback()
                    except Exception:
                        pass
                continue
            table_rows: list[dict[str, Any]] = []
            for row in rows:
                if isinstance(row, Mapping):
                    table_rows.append(dict(row))
                elif columns:
                    table_rows.append(dict(zip(columns, row, strict=False)))
            if table_rows:
                extracted[table] = table_rows
    return extracted


def _normalize_v2_source(source: Any) -> dict[str, list[dict[str, Any]]]:
    if source is None:
        return {}
    if isinstance(source, Mapping):
        normalized: dict[str, list[dict[str, Any]]] = {}
        for table in V2_EXPORT_TABLES:
            raw_rows = source.get(table)
            if not raw_rows:
                continue
            rows = [dict(row) for row in raw_rows if isinstance(row, Mapping)]
            if rows:
                normalized[table] = rows
        return normalized
    if hasattr(source, "cursor"):
        return _extract_rows_from_connection(source)
    raise TypeError("v2 export source must be a Mapping of table rows or a DB connection")


def export_v2_history_to_jsonl(
    source: Any,
    *,
    archive_dir: str | Path | None = None,
    home_dir: str | Path | None = None,
) -> V2ExportResult:
    """Export legacy v2 tables into immutable read-only JSONL files plus manifest.json."""
    target_dir = (
        Path(archive_dir)
        if archive_dir is not None
        else default_v2_archive_dir(home_dir)
    )
    target_dir.mkdir(parents=True, exist_ok=True)
    exported_at = datetime.now(UTC).isoformat()
    table_rows = _normalize_v2_source(source)

    artifacts: list[ExportedTableArtifact] = []
    total_rows = 0
    for table in V2_EXPORT_TABLES:
        rows = table_rows.get(table, [])
        out_path = target_dir / f"{table}.jsonl"
        lines = [
            json.dumps(row, ensure_ascii=False, sort_keys=True, default=_json_default)
            for row in rows
        ]
        payload = ("\n".join(lines) + "\n") if lines else ""
        if out_path.exists():
            os.chmod(out_path, stat.S_IWRITE | 0o600)
        out_path.write_text(payload, encoding="utf-8")
        _mark_read_only(out_path)
        digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        total_rows += len(rows)
        artifacts.append(
            ExportedTableArtifact(
                table=table,
                path=out_path,
                row_count=len(rows),
                sha256=digest,
            )
        )

    manifest_path = target_dir / "manifest.json"
    manifest_payload = {
        "schema_version": V2_EXPORT_SCHEMA_VERSION,
        "target_schema_version": SWARM_SCHEMA_VERSION,
        "exported_at": exported_at,
        "total_rows": total_rows,
        "tables": [
            {
                "table": item.table,
                "file": item.path.name,
                "row_count": item.row_count,
                "sha256": item.sha256,
            }
            for item in artifacts
        ],
    }
    if manifest_path.exists():
        os.chmod(manifest_path, stat.S_IWRITE | 0o600)
    manifest_path.write_text(
        json.dumps(manifest_payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    _mark_read_only(manifest_path)

    return V2ExportResult(
        archive_dir=target_dir,
        manifest_path=manifest_path,
        exported_at=exported_at,
        total_rows=total_rows,
        tables=tuple(artifacts),
    )


def load_swarm_schema_sql() -> str:
    return SCHEMA_SQL_PATH.read_text(encoding="utf-8")


def _export_if_needed(
    v2_source: Any,
    *,
    archive_dir: str | Path | None,
    home_dir: str | Path | None,
) -> V2ExportResult | None:
    if v2_source is None:
        return None
    normalized = _normalize_v2_source(v2_source)
    if not normalized:
        return None
    return export_v2_history_to_jsonl(
        normalized,
        archive_dir=archive_dir,
        home_dir=home_dir,
    )


def upgrade_to_v3(
    connection_or_repo: Any,
    *,
    archive_dir: str | Path | None = None,
    home_dir: str | Path | None = None,
    v2_source: Any = None,
) -> V3UpgradeReport:
    """Export legacy v2 rows to read-only JSONL and idempotently apply ACS v3.0 schema."""
    effective_source = v2_source
    if effective_source is None and hasattr(connection_or_repo, "cursor"):
        effective_source = connection_or_repo
    export_result = _export_if_needed(
        effective_source,
        archive_dir=archive_dir,
        home_dir=home_dir,
    )

    if hasattr(connection_or_repo, "ensure_schema"):
        already = connection_or_repo.current_schema_version() == SWARM_SCHEMA_VERSION
        connection_or_repo.ensure_schema()
        return V3UpgradeReport(
            schema_version=SWARM_SCHEMA_VERSION,
            already_initialized=already,
            export=export_result,
        )

    ddl = load_swarm_schema_sql()
    with connection_or_repo.cursor() as cursor:
        already = False
        try:
            cursor.execute(
                "SELECT schema_version FROM swarm_schema_meta WHERE schema_key = 'primary'"
            )
            row = cursor.fetchone()
            already = bool(row and row[0] == SWARM_SCHEMA_VERSION)
        except Exception:
            rollback = getattr(connection_or_repo, "rollback", None)
            if callable(rollback):
                try:
                    rollback()
                except Exception:
                    pass
        cursor.execute(ddl)
        cursor.execute(
            "INSERT INTO swarm_schema_meta(schema_key, schema_version) VALUES ('primary', %s) "
            "ON CONFLICT (schema_key) DO UPDATE SET schema_version = EXCLUDED.schema_version, "
            "upgraded_at = NOW()",
            (SWARM_SCHEMA_VERSION,),
        )
    commit = getattr(connection_or_repo, "commit", None)
    if callable(commit):
        commit()
    return V3UpgradeReport(
        schema_version=SWARM_SCHEMA_VERSION,
        already_initialized=already,
        export=export_result,
    )
