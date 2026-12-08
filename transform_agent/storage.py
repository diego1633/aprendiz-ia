"""SQLite-backed persistence for skill registry metadata and episode aggregates."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any


class ProductionStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.chmod(0o600) if self.path.exists() else None
        self.connection = sqlite3.connect(str(self.path), timeout=10)
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.execute("PRAGMA synchronous=FULL")
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS skill_versions (
                skill_id TEXT NOT NULL,
                version TEXT NOT NULL,
                state TEXT NOT NULL,
                definition_json TEXT NOT NULL,
                metrics_json TEXT NOT NULL,
                was_promoted INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (skill_id, version)
            )
            """
        )
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS active_skills (
                skill_id TEXT PRIMARY KEY,
                version TEXT NOT NULL
            )
            """
        )
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS episodes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                task_id TEXT NOT NULL,
                source_format TEXT NOT NULL,
                input_sha256 TEXT,
                route TEXT NOT NULL,
                outcome TEXT NOT NULL,
                synthetic INTEGER NOT NULL
            )
            """
        )
        self.connection.commit()

    def close(self) -> None:
        self.connection.close()

    def add_candidate(self, skill: dict[str, Any]) -> None:
        skill_id = skill["id"]
        version = skill["version"]
        with self.connection:
            self.connection.execute(
                """
                INSERT INTO skill_versions
                (skill_id, version, state, definition_json, metrics_json, was_promoted)
                VALUES (?, ?, 'candidate', ?, '{}', 0)
                """,
                (skill_id, version, json.dumps(skill, sort_keys=True)),
            )

    def activate(self, skill_id: str, version: str, metrics: dict[str, Any]) -> None:
        with self.connection:
            self.connection.execute(
                "UPDATE skill_versions SET state='rolled_back' WHERE skill_id=? AND state='active'",
                (skill_id,),
            )
            self.connection.execute(
                """
                UPDATE skill_versions
                SET state='active', metrics_json=?, was_promoted=1
                WHERE skill_id=? AND version=?
                """,
                (json.dumps(metrics, sort_keys=True), skill_id, version),
            )
            self.connection.execute(
                "INSERT OR REPLACE INTO active_skills(skill_id, version) VALUES (?, ?)",
                (skill_id, version),
            )

    def quarantine(self, skill_id: str, version: str) -> None:
        with self.connection:
            self.connection.execute(
                "UPDATE skill_versions SET state='quarantined' WHERE skill_id=? AND version=?",
                (skill_id, version),
            )
            self.connection.execute(
                "DELETE FROM active_skills WHERE skill_id=? AND version=?",
                (skill_id, version),
            )

    def get_active(self, skill_id: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            """
            SELECT sv.definition_json
            FROM active_skills a
            JOIN skill_versions sv ON sv.skill_id=a.skill_id AND sv.version=a.version
            WHERE a.skill_id=? AND sv.state='active'
            """,
            (skill_id,),
        ).fetchone()
        return json.loads(row[0]) if row else None

    def record_episode(
        self,
        *,
        timestamp: str,
        task_id: str,
        source_format: str,
        input_sha256: str | None,
        route: str,
        outcome: str,
        synthetic: bool,
    ) -> None:
        with self.connection:
            self.connection.execute(
                """
                INSERT INTO episodes
                (timestamp, task_id, source_format, input_sha256, route, outcome, synthetic)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    timestamp,
                    task_id,
                    source_format,
                    input_sha256,
                    route,
                    outcome,
                    int(synthetic),
                ),
            )

    def episode_counts(self, limit: int = 100) -> dict[str, int]:
        route = {
            row[0]: row[1]
            for row in self.connection.execute(
                "SELECT route, COUNT(*) FROM (SELECT route FROM episodes ORDER BY id DESC LIMIT ?) GROUP BY route",
                (limit,),
            )
        }
        outcome = {
            row[0]: row[1]
            for row in self.connection.execute(
                "SELECT outcome, COUNT(*) FROM (SELECT outcome FROM episodes ORDER BY id DESC LIMIT ?) GROUP BY outcome",
                (limit,),
            )
        }
        return {"routes": route, "outcomes": outcome}
